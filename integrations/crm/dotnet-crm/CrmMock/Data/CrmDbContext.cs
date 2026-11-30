using System.Text.Json;
using Microsoft.EntityFrameworkCore;
using Microsoft.EntityFrameworkCore.ChangeTracking;
using Microsoft.EntityFrameworkCore.Design;

namespace CrmMock.Data;

public class CrmDbContext(DbContextOptions<CrmDbContext> options) : DbContext(options)
{
    public DbSet<Institution> Institutions => Set<Institution>();
    public DbSet<Case> Cases => Set<Case>();
    public DbSet<CaseEmail> CaseEmails => Set<CaseEmail>();
    public DbSet<CaseDocument> CaseDocuments => Set<CaseDocument>();
    public DbSet<CaseNote> CaseNotes => Set<CaseNote>();
    public DbSet<Suggestion> Suggestions => Set<Suggestion>();

    protected override void OnModelCreating(ModelBuilder b)
    {
        b.Entity<Institution>(e =>
        {
            e.Property(i => i.Id).HasMaxLength(32);
            e.Property(i => i.FeeAed).HasPrecision(10, 2);
            // Aliases live in one JSON column: works the same on SQL Server and SQLite.
            e.Property(i => i.Aliases)
                .HasConversion(
                    v => JsonSerializer.Serialize(v, (JsonSerializerOptions?)null),
                    v => JsonSerializer.Deserialize<List<string>>(v, (JsonSerializerOptions?)null) ?? new())
                .Metadata.SetValueComparer(new ValueComparer<List<string>>(
                    (a, c) => a!.SequenceEqual(c!), v => v.Aggregate(0, (h, s) => HashCode.Combine(h, s)), v => v.ToList()));
        });

        b.Entity<Case>(e =>
        {
            e.Property(c => c.Id).HasMaxLength(32);
            e.Property(c => c.InstitutionId).HasMaxLength(32);
            e.Property(c => c.CertificateNumber).HasMaxLength(64);
            e.Property(c => c.Status).HasMaxLength(32);
            e.HasIndex(c => c.CertificateNumber);
            e.HasOne(c => c.Institution).WithMany().HasForeignKey(c => c.InstitutionId);
            e.HasMany(c => c.Emails).WithOne().HasForeignKey(x => x.CaseId);
            e.HasMany(c => c.Documents).WithOne().HasForeignKey(x => x.CaseId);
            e.HasMany(c => c.Notes).WithOne().HasForeignKey(x => x.CaseId);
            e.HasMany(c => c.Suggestions).WithOne().HasForeignKey(x => x.CaseId);
        });

        b.Entity<CaseEmail>().Property(x => x.Direction).HasConversion<string>().HasMaxLength(8);
        b.Entity<CaseDocument>().Property(x => x.Id).HasMaxLength(64);
        b.Entity<CaseNote>().Property(x => x.Kind).HasMaxLength(32);
        b.Entity<Suggestion>(e =>
        {
            e.Property(x => x.Id).HasMaxLength(64);
            e.Property(x => x.Kind).HasMaxLength(64);
            e.Property(x => x.DraftLanguage).HasMaxLength(8);
            e.Property(x => x.Status).HasConversion<string>().HasMaxLength(16);
        });
    }
}

/// <summary>Lets `dotnet ef migrations add` build the SQL Server model without starting the app.</summary>
public class DesignTimeFactory : IDesignTimeDbContextFactory<CrmDbContext>
{
    public CrmDbContext CreateDbContext(string[] args) =>
        new(new DbContextOptionsBuilder<CrmDbContext>()
            .UseSqlServer("Server=localhost;Database=CrmMock;Trusted_Connection=True;TrustServerCertificate=True")
            .Options);
}
