using CrmMock;
using CrmMock.Api;
using CrmMock.Data;
using CrmMock.Webhooks;
using Microsoft.EntityFrameworkCore;

var builder = WebApplication.CreateBuilder(args);
var config = builder.Configuration;
string FromRoot(string path) => Path.GetFullPath(Path.Combine(builder.Environment.ContentRootPath, path));

// ---- Database: SQL Server (what the company runs) or SQLite (a quick local run). Same model, same code. ----
var provider = config["Database:Provider"] ?? "SqlServer";
builder.Services.AddDbContext<CrmDbContext>(options =>
{
    if (provider.Equals("Sqlite", StringComparison.OrdinalIgnoreCase))
        options.UseSqlite(config.GetConnectionString("Sqlite") ?? "Data Source=data/crm.db");
    else if (provider.Equals("SqlServer", StringComparison.OrdinalIgnoreCase))
        options.UseSqlServer(config.GetConnectionString("SqlServer"), sql => sql.EnableRetryOnFailure());
    else
        throw new InvalidOperationException($"Database:Provider must be SqlServer or Sqlite, not '{provider}'.");
});

builder.Services.AddSingleton(new CrmPaths(
    SeedDataDir: FromRoot(config["Seed:DataPath"] ?? "../../../../data"),
    FilesDir: FromRoot(config["Storage:FilesPath"] ?? "data/files")));

// ---- API: snake_case JSON, problem-details errors, API-key auth ----
builder.Services.ConfigureHttpJsonOptions(o => CrmJson.Configure(o.SerializerOptions));
builder.Services.AddProblemDetails();
builder.Services.AddSingleton<ApiKeyAuth>();

// ---- Calls to the Copilot: queued, signed, sent in the background with retries ----
builder.Services.Configure<CopilotOptions>(config);
builder.Services.AddSingleton<CopilotOutbox>();
builder.Services.AddHostedService<CopilotDispatcher>();
builder.Services.AddHttpClient(CopilotDispatcher.ClientName, c =>
        c.BaseAddress = new Uri((config["CopilotBaseUrl"] ?? "http://localhost:8000").TrimEnd('/') + "/"))
    .AddStandardResilienceHandler(); // retries with exponential backoff + jitter, timeouts, circuit breaker

var app = builder.Build();

// Create or upgrade the schema, then seed an empty database.
using (var scope = app.Services.CreateScope())
{
    var db = scope.ServiceProvider.GetRequiredService<CrmDbContext>();
    var paths = scope.ServiceProvider.GetRequiredService<CrmPaths>();
    if (db.Database.IsSqlServer())
        await db.Database.MigrateAsync();      // the migrations in Migrations/ are generated for SQL Server
    else
    {
        Directory.CreateDirectory(FromRoot("data"));
        await db.Database.EnsureCreatedAsync(); // SQLite: build the same model directly
    }
    await Seeder.SeedAsync(db, paths.SeedDataDir, paths.FilesDir, config.GetValue("Seed:SampleDocuments", 10), app.Logger);
}

app.UseExceptionHandler();
app.UseStatusCodePages();

// The staff page: loading it starts a mock staff session (cookie) so the browser never holds the API key.
app.Use(async (http, next) =>
{
    if (http.Request.Path == "/" || http.Request.Path == "/index.html")
        http.Response.Cookies.Append(ApiKeyAuth.StaffCookie, http.RequestServices.GetRequiredService<ApiKeyAuth>().StaffToken,
            new CookieOptions { HttpOnly = true, SameSite = SameSiteMode.Strict, Secure = http.Request.IsHttps });
    await next();
});
app.UseDefaultFiles();
app.UseStaticFiles();

var api = app.MapGroup("/api").AddEndpointFilter<ApiKeyFilter>();
api.MapCopilotEndpoints();
api.MapStaffEndpoints();
app.MapGet("/health", () => Results.Ok(new { status = "ok", database = provider }));

app.Run();

public partial class Program; // lets WebApplicationFactory<Program> find the entry point in tests
