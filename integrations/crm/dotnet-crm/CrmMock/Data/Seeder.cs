using System.Text.Json;
using Microsoft.EntityFrameworkCore;

namespace CrmMock.Data;

/// <summary>Fills an empty CRM from the Copilot repo's synthetic data (data/cases.json, institutions.json,
/// documents/manifest.jsonl). Runs once: an existing database is left alone.</summary>
public static class Seeder
{
    static readonly JsonSerializerOptions Json = new() { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };

    record InstitutionRow(string Id, string NameEn, string NameAr, List<string>? Aliases, string Country, bool Accredited,
        string VerificationEmail, string? AltContactEmail, int TypicalResponseDays, bool RequiresConsentForm, decimal? FeeAed);
    record RequestRow(string RequestId, DateTimeOffset SentAt, string To, string Subject);
    record CaseRow(string CaseId, string HolderNameEn, string HolderNameAr, string InstitutionId, string Degree, string Major,
        int GraduationYear, string CertificateNumber, DateOnly OpenedAt, List<RequestRow>? Requests);
    record ManifestRow(string DocId, string File, string DocType, string CaseId);

    public static async Task SeedAsync(CrmDbContext db, string dataDir, string filesDir, int sampleDocuments, ILogger log)
    {
        if (await db.Institutions.AnyAsync()) return;
        if (!File.Exists(Path.Combine(dataDir, "cases.json")))
        {
            log.LogWarning("Seed data not found in {Dir}; starting with an empty CRM", dataDir);
            return;
        }

        var institutions = Read<List<InstitutionRow>>(Path.Combine(dataDir, "institutions.json"));
        db.Institutions.AddRange(institutions.Select(i => new Institution
        {
            Id = i.Id, NameEn = i.NameEn, NameAr = i.NameAr, Aliases = i.Aliases ?? new(), Country = i.Country,
            Accredited = i.Accredited, VerificationEmail = i.VerificationEmail, AltContactEmail = i.AltContactEmail,
            TypicalResponseDays = i.TypicalResponseDays, RequiresConsentForm = i.RequiresConsentForm, FeeAed = i.FeeAed,
        }));

        var cases = Read<List<CaseRow>>(Path.Combine(dataDir, "cases.json"));
        foreach (var c in cases)
        {
            db.Cases.Add(new Case
            {
                Id = c.CaseId, HolderNameEn = c.HolderNameEn, HolderNameAr = c.HolderNameAr, InstitutionId = c.InstitutionId,
                Degree = c.Degree, Major = c.Major, GraduationYear = c.GraduationYear,
                CertificateNumber = c.CertificateNumber, OpenedAt = c.OpenedAt,
                // The verification requests already sent become the case's outbound emails.
                Emails = (c.Requests ?? new()).Select(r => new CaseEmail
                {
                    Direction = EmailDirection.Out, From = "verify@eduverify.example", To = r.To, Subject = r.Subject,
                    Body = $"Dear Registrar,\n\nPlease verify the degree of {c.HolderNameEn} ({c.Degree}, {c.Major}, " +
                           $"{c.GraduationYear}), certificate no. {c.CertificateNumber}.\n\nRef {c.CaseId}",
                    At = r.SentAt,
                }).ToList(),
            });
        }

        // A handful of document images, copied so the CRM owns its files like a real one would.
        var manifest = Path.Combine(dataDir, "documents", "manifest.jsonl");
        if (File.Exists(manifest))
        {
            Directory.CreateDirectory(filesDir);
            var caseIds = cases.Select(c => c.CaseId).ToHashSet();
            var rows = File.ReadLines(manifest).Where(l => l.Trim().Length > 0)
                .Select(l => JsonSerializer.Deserialize<ManifestRow>(l, Json)!)
                .Where(r => caseIds.Contains(r.CaseId)).Take(sampleDocuments);
            foreach (var r in rows)
            {
                var source = Path.Combine(dataDir, r.File);
                if (!File.Exists(source)) continue;
                var name = Path.GetFileName(source);
                File.Copy(source, Path.Combine(filesDir, name), overwrite: true);
                db.CaseDocuments.Add(new CaseDocument
                {
                    Id = r.DocId, CaseId = r.CaseId, FileName = $"{r.DocType}-{name}", ContentType = "image/jpeg",
                    StoredPath = name, SizeBytes = new FileInfo(source).Length,
                    UploadedAt = DateTimeOffset.Parse("2026-11-01T09:00:00Z"),
                });
            }
        }

        await db.SaveChangesAsync();
        log.LogInformation("Seeded {Institutions} institutions and {Cases} cases from {Dir}", institutions.Count, cases.Count, dataDir);
    }

    static T Read<T>(string path) => JsonSerializer.Deserialize<T>(File.ReadAllText(path), Json)!;
}
