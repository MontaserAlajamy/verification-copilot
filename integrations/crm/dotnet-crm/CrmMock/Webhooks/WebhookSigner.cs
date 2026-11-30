using System.Security.Cryptography;
using System.Text;

namespace CrmMock.Webhooks;

public static class WebhookSigner
{
    /// <summary>`sha256=` + lowercase hex HMAC-SHA256 of the exact body bytes sent.</summary>
    public static string Sign(byte[] body, string secret) =>
        "sha256=" + Convert.ToHexString(HMACSHA256.HashData(Encoding.UTF8.GetBytes(secret), body)).ToLowerInvariant();

    public static bool Verify(byte[] body, string secret, string? header) =>
        header is not null &&
        CryptographicOperations.FixedTimeEquals(Encoding.ASCII.GetBytes(Sign(body, secret)), Encoding.ASCII.GetBytes(header));
}
