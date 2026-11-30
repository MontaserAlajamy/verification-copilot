using System.Security.Cryptography;
using System.Text;

namespace CrmMock.Api;

/// <summary>
/// The Copilot (and any service) authenticates with the X-Api-Key header. The staff page in the browser gets a
/// session cookie when it loads `/` instead: a stand-in for the CRM's real staff login, so the key never reaches
/// the browser.
/// </summary>
public class ApiKeyAuth(IConfiguration config)
{
    public const string Header = "X-Api-Key";
    public const string StaffCookie = "crm_staff";

    // New every start: a mock staff session, not a credential to keep.
    public string StaffToken { get; } = Convert.ToHexString(RandomNumberGenerator.GetBytes(16));

    public bool IsAuthorized(HttpContext http)
    {
        var expected = config["ApiKey"];
        if (!string.IsNullOrEmpty(expected) && http.Request.Headers.TryGetValue(Header, out var key)
            && SameText(key.ToString(), expected)) return true;
        return http.Request.Cookies.TryGetValue(StaffCookie, out var cookie) && SameText(cookie, StaffToken);
    }

    static bool SameText(string a, string b) =>
        CryptographicOperations.FixedTimeEquals(Encoding.UTF8.GetBytes(a), Encoding.UTF8.GetBytes(b));
}

public class ApiKeyFilter(ApiKeyAuth auth) : IEndpointFilter
{
    public ValueTask<object?> InvokeAsync(EndpointFilterInvocationContext context, EndpointFilterDelegate next) =>
        auth.IsAuthorized(context.HttpContext)
            ? next(context)
            : ValueTask.FromResult<object?>(Results.Problem(
                statusCode: StatusCodes.Status401Unauthorized, title: "Missing or invalid API key",
                detail: $"Send the key in the {ApiKeyAuth.Header} header."));
}
