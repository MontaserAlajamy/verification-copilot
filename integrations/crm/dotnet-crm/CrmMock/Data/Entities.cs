namespace CrmMock.Data;

// The CRM's own tables. Names follow a typical ASP.NET CRM, not the Copilot:
// the Copilot maps them through integrations/crm/mapping.yaml.

public class Institution
{
    public string Id { get; set; } = "";
    public string NameEn { get; set; } = "";
    public string NameAr { get; set; } = "";
    public List<string> Aliases { get; set; } = new();
    public string Country { get; set; } = "";
    public bool Accredited { get; set; }
    public string VerificationEmail { get; set; } = "";
    public string? AltContactEmail { get; set; }
    public int TypicalResponseDays { get; set; }
    public bool RequiresConsentForm { get; set; }
    public decimal? FeeAed { get; set; }   // null: no fee
}

public class Case
{
    public string Id { get; set; } = "";              // e.g. EV-2026-0001, also the reference staff quote
    public string HolderNameEn { get; set; } = "";
    public string HolderNameAr { get; set; } = "";
    public string InstitutionId { get; set; } = "";
    public Institution? Institution { get; set; }
    public string Degree { get; set; } = "";
    public string Major { get; set; } = "";
    public int GraduationYear { get; set; }
    public string CertificateNumber { get; set; } = "";
    public DateOnly OpenedAt { get; set; }
    public string Status { get; set; } = "open";

    public List<CaseEmail> Emails { get; set; } = new();
    public List<CaseDocument> Documents { get; set; } = new();
    public List<CaseNote> Notes { get; set; } = new();
    public List<Suggestion> Suggestions { get; set; } = new();
}

public enum EmailDirection { In, Out }

public class CaseEmail
{
    public int Id { get; set; }
    public string CaseId { get; set; } = "";
    public EmailDirection Direction { get; set; }
    public string From { get; set; } = "";
    public string To { get; set; } = "";
    public string Subject { get; set; } = "";
    public string Body { get; set; } = "";
    public DateTimeOffset At { get; set; }
}

public class CaseDocument
{
    public string Id { get; set; } = "";              // DOC-0001 for seeded files, DOC-<guid> for uploads
    public string CaseId { get; set; } = "";
    public string FileName { get; set; } = "";
    public string ContentType { get; set; } = "application/octet-stream";
    public string StoredPath { get; set; } = "";      // relative to Storage:FilesPath
    public long SizeBytes { get; set; }
    public DateTimeOffset UploadedAt { get; set; }
}

public class CaseNote
{
    public int Id { get; set; }
    public string CaseId { get; set; } = "";
    public string Author { get; set; } = "";
    public string Kind { get; set; } = "note";        // note | ai_analysis
    public string Body { get; set; } = "";
    public DateTimeOffset CreatedAt { get; set; }
}

public enum SuggestionStatus { Pending, Approved, Rejected, Edited }

public class Suggestion
{
    public string Id { get; set; } = "";              // the Copilot's suggestion_id
    public string CaseId { get; set; } = "";
    public string Kind { get; set; } = "";
    public string Rule { get; set; } = "";
    public string DraftTo { get; set; } = "";
    public string DraftSubject { get; set; } = "";
    public string DraftBody { get; set; } = "";
    public string DraftLanguage { get; set; } = "en";
    public SuggestionStatus Status { get; set; } = SuggestionStatus.Pending;
    public string? DecidedBy { get; set; }
    public DateTimeOffset? DecidedAt { get; set; }
    public DateTimeOffset CreatedAt { get; set; }
}
