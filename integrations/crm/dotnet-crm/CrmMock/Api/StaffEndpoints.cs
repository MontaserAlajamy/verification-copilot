using System.Text.Json;
using CrmMock.Data;
using CrmMock.Webhooks;
using static CrmMock.Api.CopilotEndpoints;

namespace CrmMock.Api;

/// <summary>What CRM staff (the page at `/`) and tests do. Each action that the Copilot must hear about is queued
/// to it as a signed call, so the request returns at once.</summary>
public static class StaffEndpoints
{
    public const string EventsPath = "v1/integrations/crm/events";
    public static string DecisionPath(string suggestionId) =>
        $"v1/integrations/crm/suggestions/{Uri.EscapeDataString(suggestionId)}/decision";

    public static RouteGroupBuilder MapStaffEndpoints(this RouteGroupBuilder api)
    {
        api.MapPost("/cases/{caseId}/emails", AddInboundEmail);
        api.MapPost("/cases/{caseId}/documents", UploadDocument).DisableAntiforgery();
        api.MapPost("/suggestions/{id}/decision", Decide);
        api.MapGet("/samples/replies", SampleReplies);
        api.MapGet("/samples/documents", SampleDocuments);
        api.MapGet("/samples/documents/{docId}/content", SampleDocumentContent);
        return api;
    }

    static async Task<IResult> AddInboundEmail(string caseId, NewInboundEmail input, CrmDbContext db, CopilotOutbox outbox)
    {
        if (string.IsNullOrWhiteSpace(input.From) || string.IsNullOrWhiteSpace(input.Body))
            return Results.ValidationProblem(new Dictionary<string, string[]> { ["from"] = ["Required."], ["body"] = ["Required."] });
        if (await db.Cases.FindAsync(caseId) is null) return NotFound("Case", caseId);

        var email = new CaseEmail
        {
            CaseId = caseId, Direction = EmailDirection.In, From = input.From, To = input.To ?? "verify@eduverify.example",
            Subject = input.Subject ?? "", Body = input.Body, At = input.ReceivedAt ?? DateTimeOffset.UtcNow,
        };
        db.CaseEmails.Add(email);
        await db.SaveChangesAsync();

        var eventId = Guid.NewGuid().ToString();
        outbox.Enqueue(EventsPath, new
        {
            type = "email.received", event_id = eventId, occurred_at = DateTimeOffset.UtcNow,
            email = new
            {
                crm_email_id = email.Id.ToString(), crm_case_id = caseId, from = email.From, to = email.To,
                subject = email.Subject, body = email.Body, received_at = email.At, attachments = Array.Empty<object>(),
            },
        }, eventId);
        return Results.Created($"/api/cases/{caseId}", new { email = EmailDto.Of(email), event_id = eventId });
    }

    static async Task<IResult> UploadDocument(string caseId, IFormFile? file, CrmDbContext db, CopilotOutbox outbox,
        HttpContext http, IConfiguration config, CrmPaths paths)
    {
        if (file is null || file.Length == 0)
            return Results.ValidationProblem(new Dictionary<string, string[]> { ["file"] = ["Send one file as multipart field 'file'."] });
        if (await db.Cases.FindAsync(caseId) is null) return NotFound("Case", caseId);

        var id = "DOC-" + Guid.NewGuid().ToString("N")[..12];
        var stored = id + Path.GetExtension(file.FileName).ToLowerInvariant();
        var dir = paths.FilesDir;
        Directory.CreateDirectory(dir);
        await using (var target = File.Create(Path.Combine(dir, stored)))
            await file.CopyToAsync(target);

        var doc = new CaseDocument
        {
            Id = id, CaseId = caseId, FileName = Path.GetFileName(file.FileName), StoredPath = stored,
            ContentType = string.IsNullOrEmpty(file.ContentType) ? "application/octet-stream" : file.ContentType,
            SizeBytes = file.Length, UploadedAt = DateTimeOffset.UtcNow,
        };
        db.CaseDocuments.Add(doc);
        await db.SaveChangesAsync();

        var dto = DocumentDto.Of(doc, PublicBaseUrl(http, config));
        var eventId = Guid.NewGuid().ToString();
        outbox.Enqueue(EventsPath, new
        {
            type = "document.uploaded", event_id = eventId, occurred_at = DateTimeOffset.UtcNow,
            document = new
            {
                crm_document_id = doc.Id, crm_case_id = caseId, file_name = doc.FileName, mime = doc.ContentType,
                download_url = dto.DownloadUrl,
            },
        }, eventId);
        return Results.Created(dto.DownloadUrl, new { document = dto, event_id = eventId });
    }

    // approve | reject | edit (the past tense is accepted too). The decision is saved, then forwarded to the Copilot.
    static async Task<IResult> Decide(string id, StaffDecision input, CrmDbContext db, CopilotOutbox outbox)
    {
        SuggestionStatus? status = input.Decision?.Trim().ToLowerInvariant() switch
        {
            "approve" or "approved" => SuggestionStatus.Approved,
            "reject" or "rejected" => SuggestionStatus.Rejected,
            "edit" or "edited" => SuggestionStatus.Edited,
            _ => null,
        };
        if (status is null)
            return Results.ValidationProblem(new Dictionary<string, string[]> { ["decision"] = ["approve, reject or edit."] });
        if (status == SuggestionStatus.Edited && input.Draft is null)
            return Results.ValidationProblem(new Dictionary<string, string[]> { ["draft"] = ["An edit needs the edited draft."] });

        var s = await db.Suggestions.FindAsync(id);
        if (s is null) return NotFound("Suggestion", id);
        if (s.Status != SuggestionStatus.Pending)
            return Results.Problem(statusCode: StatusCodes.Status409Conflict, title: "Already decided",
                detail: $"Suggestion {id} is {s.Status.ToString().ToLowerInvariant()}.");

        if (input.Draft is { } d)
        {
            s.DraftTo = d.To ?? s.DraftTo; s.DraftSubject = d.Subject ?? s.DraftSubject;
            s.DraftBody = d.Body ?? s.DraftBody; s.DraftLanguage = d.Language ?? s.DraftLanguage;
        }
        s.Status = status.Value;
        s.DecidedBy = string.IsNullOrWhiteSpace(input.DecidedBy) ? "staff" : input.DecidedBy;
        s.DecidedAt = DateTimeOffset.UtcNow;
        await db.SaveChangesAsync();

        var dto = SuggestionDto.Of(s);
        var eventId = outbox.Enqueue(DecisionPath(s.Id), new { decision = s.Status, decided_by = s.DecidedBy, draft = dto.Draft });
        return Results.Ok(new { suggestion = dto, event_id = eventId });
    }

    // ---- Sample data for the staff page's quick buttons (from the Copilot repo's evals and documents) ----

    static IResult SampleReplies(string? caseId, CrmPaths paths)
    {
        var file = Path.Combine(paths.SeedDataDir, "..", "evals", "replies.jsonl");
        if (!File.Exists(file)) return Results.Ok(Array.Empty<object>());
        var all = File.ReadLines(file).Where(l => l.Trim().Length > 0).Select(l => JsonDocument.Parse(l).RootElement).ToList();
        string? CaseOf(JsonElement r) => r.TryGetProperty("expected", out var e) && e.TryGetProperty("case_id", out var c) ? c.GetString() : null;
        var forCase = all.Where(r => CaseOf(r) == caseId).ToList();
        var picked = (forCase.Count > 0 ? forCase : all.Where(r => CaseOf(r) is not null)).Take(4);
        return Results.Ok(picked.Select(r => new
        {
            id = r.GetProperty("id").GetString(),
            label = r.GetProperty("expected").GetProperty("label").GetString(),
            from = r.GetProperty("from").GetString(), subject = r.GetProperty("subject").GetString(),
            body = r.GetProperty("body").GetString(),
        }));
    }

    static IResult SampleDocuments(string? caseId, CrmPaths paths)
    {
        var manifest = Path.Combine(paths.SeedDataDir, "documents", "manifest.jsonl");
        if (!File.Exists(manifest)) return Results.Ok(Array.Empty<object>());
        var rows = File.ReadLines(manifest).Where(l => l.Trim().Length > 0).Select(l => JsonDocument.Parse(l).RootElement)
            .Select(r => new { doc_id = r.GetProperty("doc_id").GetString(), case_id = r.GetProperty("case_id").GetString(),
                               doc_type = r.GetProperty("doc_type").GetString() }).ToList();
        var forCase = rows.Where(r => r.case_id == caseId).ToList();
        return Results.Ok((forCase.Count > 0 ? forCase : rows).Take(3));
    }

    static IResult SampleDocumentContent(string docId, CrmPaths paths)
    {
        if (!System.Text.RegularExpressions.Regex.IsMatch(docId, "^DOC-[0-9]{4}$")) return NotFound("Sample document", docId);
        var path = Path.Combine(paths.SeedDataDir, "documents", docId + ".jpg");
        return File.Exists(path) ? Results.File(path, "image/jpeg", docId + ".jpg") : NotFound("Sample document", docId);
    }
}
