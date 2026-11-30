using System.Collections.Concurrent;
using System.Net;
using System.Threading.Channels;
using CrmMock.Data;
using CrmMock.Webhooks;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Mvc.Testing;
using Microsoft.AspNetCore.TestHost;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.DependencyInjection;

namespace CrmMock.Tests;

/// <summary>
/// The CRM in memory, on a fresh database per instance. SQLite by default; set CRM_TEST_SQLSERVER to a SQL Server
/// connection string (without Database=) to run the same tests on SQL Server, migrations included.
/// Calls to the Copilot go to <see cref="Copilot"/> instead of the network.
/// </summary>
public sealed class CrmFactory : WebApplicationFactory<Program>
{
    public const string ApiKey = "test-api-key";
    public const string Secret = "test-webhook-secret";

    public FakeCopilot Copilot { get; } = new();
    readonly string _dir = Directory.CreateTempSubdirectory("crm-test-").FullName;
    readonly string? _sqlServer = Environment.GetEnvironmentVariable("CRM_TEST_SQLSERVER");
    readonly string _dbName = "CrmMockTest_" + Guid.NewGuid().ToString("N")[..8];

    public static bool OnSqlServer => !string.IsNullOrEmpty(Environment.GetEnvironmentVariable("CRM_TEST_SQLSERVER"));

    protected override void ConfigureWebHost(IWebHostBuilder builder)
    {
        if (_sqlServer is null)
        {
            builder.UseSetting("Database:Provider", "Sqlite");
            builder.UseSetting("ConnectionStrings:Sqlite", $"Data Source={Path.Combine(_dir, "crm.db")}");
        }
        else
        {
            builder.UseSetting("Database:Provider", "SqlServer");
            builder.UseSetting("ConnectionStrings:SqlServer", $"{_sqlServer.TrimEnd(';')};Database={_dbName}");
        }
        builder.UseSetting("ApiKey", ApiKey);
        builder.UseSetting("WebhookSecret", Secret);
        builder.UseSetting("CopilotBaseUrl", "http://copilot.test");
        builder.UseSetting("Storage:FilesPath", Path.Combine(_dir, "files"));
        builder.UseSetting("Seed:SampleDocuments", "3");

        builder.ConfigureTestServices(services =>
            services.AddHttpClient(CopilotDispatcher.ClientName).ConfigurePrimaryHttpMessageHandler(() => Copilot));
    }

    public HttpClient CreateApiClient(string? key = ApiKey)
    {
        var client = CreateClient();
        if (key is not null) client.DefaultRequestHeaders.Add("X-Api-Key", key);
        return client;
    }

    public override async ValueTask DisposeAsync()
    {
        if (_sqlServer is not null)
        {
            using var scope = Services.CreateScope();
            await scope.ServiceProvider.GetRequiredService<CrmDbContext>().Database.EnsureDeletedAsync();
        }
        await base.DisposeAsync();
        try { Directory.Delete(_dir, recursive: true); } catch (IOException) { }
    }
}

public record CapturedRequest(string Path, Dictionary<string, string> Headers, byte[] Body);

/// <summary>Stands in for the Copilot: records every request, answers 202 (or a queued failure first).</summary>
public sealed class FakeCopilot : HttpMessageHandler
{
    readonly Channel<CapturedRequest> _received = Channel.CreateUnbounded<CapturedRequest>();
    public ConcurrentQueue<HttpStatusCode> FailFirst { get; } = new();
    public int Calls;

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
    {
        Interlocked.Increment(ref Calls);
        var body = request.Content is null ? [] : await request.Content.ReadAsByteArrayAsync(ct);
        if (FailFirst.TryDequeue(out var failure)) return new HttpResponseMessage(failure);

        var headers = request.Headers.ToDictionary(h => h.Key, h => string.Join(",", h.Value));
        _received.Writer.TryWrite(new CapturedRequest(request.RequestUri!.AbsolutePath, headers, body));
        return new HttpResponseMessage(HttpStatusCode.Accepted)
        {
            Content = new StringContent("""{"accepted": true, "job_id": "job-1"}""", System.Text.Encoding.UTF8, "application/json"),
        };
    }

    public async Task<CapturedRequest> NextAsync(int seconds = 15)
    {
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(seconds));
        return await _received.Reader.ReadAsync(timeout.Token);
    }
}
