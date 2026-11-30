using System.Text.Json;
using System.Threading.Channels;

namespace CrmMock.Webhooks;

/// <summary>One signed POST to the Copilot: a webhook event or a staff decision.</summary>
public record OutboundMessage(string Path, string EventId, byte[] Body);

/// <summary>In-process queue: endpoints drop a message here and return at once; <see cref="CopilotDispatcher"/> sends it.
/// A real CRM would use a durable outbox table or a message broker instead.</summary>
public class CopilotOutbox
{
    readonly Channel<OutboundMessage> _channel = Channel.CreateUnbounded<OutboundMessage>();

    public ChannelReader<OutboundMessage> Reader => _channel.Reader;

    public string Enqueue(string path, object payload, string? eventId = null)
    {
        eventId ??= Guid.NewGuid().ToString();
        var body = JsonSerializer.SerializeToUtf8Bytes(payload, CrmJson.Options);
        _channel.Writer.TryWrite(new OutboundMessage(path, eventId, body));
        return eventId;
    }
}
