using System.Net.Http.Headers;
using Microsoft.Extensions.Options;

namespace CrmMock.Webhooks;

public class CopilotOptions
{
    public string CopilotBaseUrl { get; set; } = "http://localhost:8000";
    public string WebhookSecret { get; set; } = "";
}

/// <summary>Sends queued messages to the Copilot, signed with the shared secret. Retries (with backoff) come from the
/// resilience handler on the "copilot" HttpClient, so this loop stays plain.</summary>
public class CopilotDispatcher(CopilotOutbox outbox, IHttpClientFactory http, IOptions<CopilotOptions> options,
    ILogger<CopilotDispatcher> log) : BackgroundService
{
    public const string ClientName = "copilot";

    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        await foreach (var message in outbox.Reader.ReadAllAsync(stoppingToken))
        {
            try
            {
                using var request = new HttpRequestMessage(HttpMethod.Post, message.Path)
                {
                    Content = new ByteArrayContent(message.Body),
                };
                request.Content.Headers.ContentType = new MediaTypeHeaderValue("application/json");
                request.Headers.Add("X-Event-Id", message.EventId);
                request.Headers.Add("X-Signature", WebhookSigner.Sign(message.Body, options.Value.WebhookSecret));
                request.Headers.Add("X-Timestamp", DateTimeOffset.UtcNow.ToUnixTimeSeconds().ToString()); // replay window

                using var response = await http.CreateClient(ClientName).SendAsync(request, stoppingToken);
                log.LogInformation("Copilot {Path} event {EventId} -> {Status}", message.Path, message.EventId, (int)response.StatusCode);
            }
            catch (Exception ex) when (ex is not OperationCanceledException)
            {
                log.LogWarning(ex, "Copilot {Path} event {EventId} failed after retries", message.Path, message.EventId);
            }
        }
    }
}
