using CrmMock.Data;

namespace CrmMock.Api;

// What goes over the wire (snake_case JSON). Kept apart from the entities so the tables can change freely.

public record InstitutionDto(string Id, string NameEn, string NameAr, List<string> Aliases, string Country, bool Accredited,
    string VerificationEmail, string? AltContactEmail, int TypicalResponseDays, bool RequiresConsentForm, decimal? FeeAed)
{
    public static InstitutionDto Of(Institution i) => new(i.Id, i.NameEn, i.NameAr, i.Aliases, i.Country, i.Accredited,
        i.VerificationEmail, i.AltContactEmail, i.TypicalResponseDays, i.RequiresConsentForm, i.FeeAed);
}

public record CaseSummaryDto(string CaseId, string Reference, string HolderNameEn, string HolderNameAr, string InstitutionId,
    string? InstitutionName, string CertificateNumber, int GraduationYear, DateOnly OpenedAt, string Status);

public record EmailDto(string EmailId, string Direction, string From, string To, string Subject, string Body, DateTimeOffset At)
{
    public static EmailDto Of(CaseEmail e) =>
        new(e.Id.ToString(), e.Direction == EmailDirection.In ? "in" : "out", e.From, e.To, e.Subject, e.Body, e.At);
}

public record DocumentDto(string DocumentId, string CaseId, string FileName, string Mime, long SizeBytes,
    DateTimeOffset UploadedAt, string DownloadUrl)
{
    public static DocumentDto Of(CaseDocument d, string baseUrl) => new(d.Id, d.CaseId, d.FileName, d.ContentType,
        d.SizeBytes, d.UploadedAt, $"{baseUrl}/api/documents/{Uri.EscapeDataString(d.Id)}/content");
}

public record NoteDto(string NoteId, string Author, string Kind, string Body, DateTimeOffset CreatedAt)
{
    public static NoteDto Of(CaseNote n) => new(n.Id.ToString(), n.Author, n.Kind, n.Body, n.CreatedAt);
}

public record DraftDto(string To, string Subject, string Body, string Language);

public record SuggestionDto(string SuggestionId, string CaseId, string Kind, string Rule, DraftDto Draft,
    SuggestionStatus Status, string? DecidedBy, DateTimeOffset? DecidedAt, DateTimeOffset CreatedAt)
{
    public static SuggestionDto Of(Suggestion s) => new(s.Id, s.CaseId, s.Kind, s.Rule,
        new DraftDto(s.DraftTo, s.DraftSubject, s.DraftBody, s.DraftLanguage), s.Status, s.DecidedBy, s.DecidedAt, s.CreatedAt);
}

public record CaseDto(string CaseId, string Reference, string HolderNameEn, string HolderNameAr, string InstitutionId,
    string? InstitutionName, InstitutionDto? Institution, string Degree, string Major, int GraduationYear, string CertificateNumber,
    DateOnly OpenedAt, string Status, List<EmailDto> Emails, List<DocumentDto> Documents, List<NoteDto> Notes,
    List<SuggestionDto> Suggestions);

// Request bodies
public record NewNote(string? Author, string? Body, string? Kind);
public record NewSuggestion(string? SuggestionId, string? Kind, string? Rule, DraftDto? Draft, string? Status);
public record NewInboundEmail(string? From, string? To, string? Subject, string? Body, DateTimeOffset? ReceivedAt);
public record StaffDecision(string? Decision, string? DecidedBy, DraftDto? Draft);
