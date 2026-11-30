using CrmMock.Data;
using Microsoft.EntityFrameworkCore;

namespace CrmMock.Api;

/// <summary>The endpoints the Verification Copilot calls (CONTRACT.md section 2).</summary>
public static class CopilotEndpoints
{
    public static RouteGroupBuilder MapCopilotEndpoints(this RouteGroupBuilder api)
    {
        api.MapGet("/cases", SearchCases);
        api.MapGet("/cases/{caseId}", GetCase);
        api.MapGet("/institutions/{id}", async (string id, CrmDbContext db) =>
            await db.Institutions.FindAsync(id) is { } i ? Results.Ok(InstitutionDto.Of(i)) : NotFound("Institution", id));
        api.MapGet("/documents/{id}/content", GetDocumentContent);
        api.MapPost("/cases/{caseId}/notes", AddNote);
        api.MapPost("/cases/{caseId}/suggestions", AddSuggestion);
        return api;
    }

    // Matches the reference, the certificate number and both names (LIKE: case-insensitive on SQL Server and SQLite).
    static async Task<IResult> SearchCases(string? search, int? limit, CrmDbContext db)
    {
        var query = db.Cases.AsNoTracking();
        if (!string.IsNullOrWhiteSpace(search))
        {
            var pattern = "%" + search.Trim().Replace(@"\", @"\\").Replace("%", @"\%").Replace("_", @"\_") + "%";
            query = query.Where(c => EF.Functions.Like(c.Id, pattern, @"\") || EF.Functions.Like(c.CertificateNumber, pattern, @"\")
                                     || EF.Functions.Like(c.HolderNameEn, pattern, @"\") || EF.Functions.Like(c.HolderNameAr, pattern, @"\"));
        }
        var rows = await query.OrderBy(c => c.Id).Take(Math.Clamp(limit ?? 100, 1, 500))
            .Select(c => new CaseSummaryDto(c.Id, c.Id, c.HolderNameEn, c.HolderNameAr, c.InstitutionId,
                c.Institution!.NameEn, c.CertificateNumber, c.GraduationYear, c.OpenedAt, c.Status))
            .ToListAsync();
        return Results.Ok(rows);
    }

    static async Task<IResult> GetCase(string caseId, CrmDbContext db, HttpContext http, IConfiguration config)
    {
        var c = await db.Cases.AsNoTracking().AsSplitQuery()
            .Include(x => x.Institution).Include(x => x.Emails).Include(x => x.Documents)
            .Include(x => x.Notes).Include(x => x.Suggestions)
            .FirstOrDefaultAsync(x => x.Id == caseId);
        if (c is null) return NotFound("Case", caseId);

        var baseUrl = PublicBaseUrl(http, config);
        return Results.Ok(new CaseDto(c.Id, c.Id, c.HolderNameEn, c.HolderNameAr, c.InstitutionId, c.Institution?.NameEn,
            c.Institution is null ? null : InstitutionDto.Of(c.Institution), c.Degree, c.Major, c.GraduationYear,
            c.CertificateNumber, c.OpenedAt, c.Status,
            c.Emails.OrderBy(e => e.At).Select(EmailDto.Of).ToList(),
            c.Documents.OrderBy(d => d.UploadedAt).Select(d => DocumentDto.Of(d, baseUrl)).ToList(),
            c.Notes.OrderBy(n => n.CreatedAt).Select(NoteDto.Of).ToList(),
            c.Suggestions.OrderByDescending(s => s.CreatedAt).Select(SuggestionDto.Of).ToList()));
    }

    static async Task<IResult> GetDocumentContent(string id, CrmDbContext db, CrmPaths paths)
    {
        var doc = await db.CaseDocuments.FindAsync(id);
        if (doc is null) return NotFound("Document", id);
        var path = Path.Combine(paths.FilesDir, doc.StoredPath);
        return File.Exists(path)
            ? Results.File(path, doc.ContentType, doc.FileName)
            : Results.Problem(statusCode: 410, title: "Document file missing", detail: $"No file on disk for {id}.");
    }

    static async Task<IResult> AddNote(string caseId, NewNote input, CrmDbContext db)
    {
        if (string.IsNullOrWhiteSpace(input.Body))
            return Results.ValidationProblem(new Dictionary<string, string[]> { ["body"] = ["A note needs a body."] });
        if (await db.Cases.FindAsync(caseId) is null) return NotFound("Case", caseId);

        var note = new CaseNote
        {
            CaseId = caseId, Author = input.Author ?? "unknown", Kind = input.Kind ?? "note", Body = input.Body,
            CreatedAt = DateTimeOffset.UtcNow,
        };
        db.CaseNotes.Add(note);
        await db.SaveChangesAsync();
        return Results.Created($"/api/cases/{caseId}/notes/{note.Id}", NoteDto.Of(note));
    }

    // Idempotent on suggestion_id: the Copilot may retry, the CRM keeps one row.
    static async Task<IResult> AddSuggestion(string caseId, NewSuggestion input, CrmDbContext db)
    {
        var errors = new Dictionary<string, string[]>();
        if (string.IsNullOrWhiteSpace(input.SuggestionId)) errors["suggestion_id"] = ["Required."];
        if (string.IsNullOrWhiteSpace(input.Kind)) errors["kind"] = ["Required."];
        if (input.Draft is null) errors["draft"] = ["Required: to, subject, body, language."];
        if (errors.Count > 0) return Results.ValidationProblem(errors);
        if (await db.Cases.FindAsync(caseId) is null) return NotFound("Case", caseId);

        if (await db.Suggestions.FindAsync(input.SuggestionId) is { } existing)
            return Results.Ok(SuggestionDto.Of(existing));

        var s = new Suggestion
        {
            Id = input.SuggestionId!, CaseId = caseId, Kind = input.Kind!, Rule = input.Rule ?? "",
            DraftTo = input.Draft!.To ?? "", DraftSubject = input.Draft.Subject ?? "", DraftBody = input.Draft.Body ?? "",
            DraftLanguage = input.Draft.Language ?? "en", Status = SuggestionStatus.Pending, CreatedAt = DateTimeOffset.UtcNow,
        };
        db.Suggestions.Add(s);
        await db.SaveChangesAsync();
        return Results.Created($"/api/suggestions/{s.Id}", SuggestionDto.Of(s));
    }

    internal static IResult NotFound(string what, string id) =>
        Results.Problem(statusCode: StatusCodes.Status404NotFound, title: $"{what} not found", detail: $"No {what.ToLowerInvariant()} '{id}'.");

    internal static string PublicBaseUrl(HttpContext http, IConfiguration config) =>
        (config["PublicBaseUrl"] is { Length: > 0 } url ? url : $"{http.Request.Scheme}://{http.Request.Host}").TrimEnd('/');

}
