using System.Net;
using System.Net.Http.Headers;
using System.Net.Http.Json;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.DependencyInjection;

namespace CrmMock.Tests;

public class CrmApiTests
{
    const string Case = "EV-2026-0001";

    [Fact]
    public async Task Api_requires_the_api_key()
    {
        using var crm = new CrmFactory();

        var none = await crm.CreateApiClient(key: null).GetAsync($"/api/cases/{Case}");
        var wrong = await crm.CreateApiClient("not-the-key").GetAsync($"/api/cases/{Case}");
        var right = await crm.CreateApiClient().GetAsync($"/api/cases/{Case}");

        Assert.Equal(HttpStatusCode.Unauthorized, none.StatusCode);
        Assert.Equal("application/problem+json", none.Content.Headers.ContentType?.MediaType);
        Assert.Equal(HttpStatusCode.Unauthorized, wrong.StatusCode);
        Assert.Equal(HttpStatusCode.OK, right.StatusCode);
    }

    [Fact]
    public async Task Database_is_seeded_and_searchable()
    {
        using var crm = new CrmFactory();
        var api = crm.CreateApiClient();

        var c = await api.GetFromJsonAsync<JsonElement>($"/api/cases/{Case}");
        Assert.Equal("Layla Mansour", c.GetProperty("holder_name_en").GetString());
        Assert.Equal("ليلى منصور", c.GetProperty("holder_name_ar").GetString());
        Assert.Equal("INST-01", c.GetProperty("institution").GetProperty("id").GetString());

        var byName = await api.GetFromJsonAsync<JsonElement[]>("/api/cases?search=layla");
        Assert.Contains(byName!, x => x.GetProperty("case_id").GetString() == Case);
        var byCert = await api.GetFromJsonAsync<JsonElement[]>("/api/cases?search=ALW-2025-2112");
        Assert.Equal(Case, Assert.Single(byCert!).GetProperty("case_id").GetString());
        var byArabic = await api.GetFromJsonAsync<JsonElement[]>("/api/cases?search=" + Uri.EscapeDataString("ليلى منصور"));
        Assert.Contains(byArabic!, x => x.GetProperty("case_id").GetString() == Case);

        var institution = await api.GetFromJsonAsync<JsonElement>("/api/institutions/INST-01");
        Assert.Equal("Al Waha University", institution.GetProperty("name_en").GetString());

        var missing = await api.GetAsync("/api/cases/EV-0000");
        Assert.Equal(HttpStatusCode.NotFound, missing.StatusCode);
        Assert.Equal("application/problem+json", missing.Content.Headers.ContentType?.MediaType);

        // The provider under test really is the one asked for.
        using var scope = crm.Services.CreateScope();
        var db = scope.ServiceProvider.GetRequiredService<CrmMock.Data.CrmDbContext>();
        Assert.Equal(CrmFactory.OnSqlServer, db.Database.IsSqlServer());
    }

    [Fact]
    public async Task Copilot_notes_and_suggestions_are_stored()
    {
        using var crm = new CrmFactory();
        var api = crm.CreateApiClient();

        var note = await api.PostAsJsonAsync($"/api/cases/{Case}/notes",
            new { author = "Verification Copilot", body = "Reply confirms the degree.", kind = "ai_analysis" });
        Assert.Equal(HttpStatusCode.Created, note.StatusCode);

        var suggestion = new
        {
            suggestion_id = "sug-1", kind = "send_consent_form", rule = "consent_required",
            draft = new { to = "registrar@alwaha.edu.test", subject = "Consent form", body = "Attached.", language = "en" },
            status = "pending",
        };
        Assert.Equal(HttpStatusCode.Created, (await api.PostAsJsonAsync($"/api/cases/{Case}/suggestions", suggestion)).StatusCode);
        Assert.Equal(HttpStatusCode.OK, (await api.PostAsJsonAsync($"/api/cases/{Case}/suggestions", suggestion)).StatusCode);

        var bad = await api.PostAsJsonAsync($"/api/cases/{Case}/notes", new { author = "x" });
        Assert.Equal(HttpStatusCode.BadRequest, bad.StatusCode);

        var c = await api.GetFromJsonAsync<JsonElement>($"/api/cases/{Case}");
        Assert.Equal("ai_analysis", Assert.Single(c.GetProperty("notes").EnumerateArray()).GetProperty("kind").GetString());
        var s = Assert.Single(c.GetProperty("suggestions").EnumerateArray());
        Assert.Equal("pending", s.GetProperty("status").GetString());
        Assert.Equal("Attached.", s.GetProperty("draft").GetProperty("body").GetString());
    }

    [Fact]
    public async Task Inbound_email_sends_a_signed_webhook()
    {
        using var crm = new CrmFactory();
        var api = crm.CreateApiClient();

        var response = await api.PostAsJsonAsync($"/api/cases/{Case}/emails",
            new { from = "registrar@alwaha.edu.test", subject = "Re: Ref EV-2026-0001", body = "Confirmed." });
        Assert.Equal(HttpStatusCode.Created, response.StatusCode);

        var hook = await crm.Copilot.NextAsync();
        Assert.Equal("/v1/integrations/crm/events", hook.Path);
        AssertSigned(hook);

        var json = JsonDocument.Parse(hook.Body).RootElement;
        Assert.Equal("email.received", json.GetProperty("type").GetString());
        Assert.Equal(hook.Headers["X-Event-Id"], json.GetProperty("event_id").GetString());
        var email = json.GetProperty("email");
        Assert.Equal(Case, email.GetProperty("crm_case_id").GetString());
        Assert.Equal("registrar@alwaha.edu.test", email.GetProperty("from").GetString());
        Assert.Equal("Confirmed.", email.GetProperty("body").GetString());
        Assert.Equal(JsonValueKind.Array, email.GetProperty("attachments").ValueKind);
    }

    [Fact]
    public async Task Document_upload_sends_a_download_url_that_works()
    {
        using var crm = new CrmFactory();
        var api = crm.CreateApiClient();
        var bytes = new byte[] { 0xFF, 0xD8, 0xFF, 0xE0, 1, 2, 3 };

        using var form = new MultipartFormDataContent();
        var file = new ByteArrayContent(bytes);
        file.Headers.ContentType = new MediaTypeHeaderValue("image/jpeg");
        form.Add(file, "file", "certificate.jpg");
        Assert.Equal(HttpStatusCode.Created, (await api.PostAsync($"/api/cases/{Case}/documents", form)).StatusCode);

        var hook = await crm.Copilot.NextAsync();
        AssertSigned(hook);
        var doc = JsonDocument.Parse(hook.Body).RootElement.GetProperty("document");
        Assert.Equal("image/jpeg", doc.GetProperty("mime").GetString());

        var url = new Uri(doc.GetProperty("download_url").GetString()!);
        Assert.Equal(bytes, await api.GetByteArrayAsync(url.PathAndQuery));
    }

    [Fact]
    public async Task Staff_decision_is_saved_and_forwarded_to_the_copilot()
    {
        using var crm = new CrmFactory();
        var api = crm.CreateApiClient();
        await api.PostAsJsonAsync($"/api/cases/{Case}/suggestions", new
        {
            suggestion_id = "sug-42", kind = "chase", rule = "no_reply_14d",
            draft = new { to = "registrar@alwaha.edu.test", subject = "Reminder", body = "Any news?", language = "en" },
        });

        var decided = await api.PostAsJsonAsync("/api/suggestions/sug-42/decision", new
        {
            decision = "edit", decided_by = "mona",
            draft = new { to = "records@alwaha.edu.test", subject = "Reminder", body = "Any news, please?", language = "en" },
        });
        Assert.Equal(HttpStatusCode.OK, decided.StatusCode);

        var call = await crm.Copilot.NextAsync();
        Assert.Equal("/v1/integrations/crm/suggestions/sug-42/decision", call.Path);
        AssertSigned(call);
        var json = JsonDocument.Parse(call.Body).RootElement;
        Assert.Equal("edited", json.GetProperty("decision").GetString());
        Assert.Equal("mona", json.GetProperty("decided_by").GetString());
        Assert.Equal("records@alwaha.edu.test", json.GetProperty("draft").GetProperty("to").GetString());

        var again = await api.PostAsJsonAsync("/api/suggestions/sug-42/decision", new { decision = "approve" });
        Assert.Equal(HttpStatusCode.Conflict, again.StatusCode);
    }

    [Fact]
    public async Task Webhook_is_retried_when_the_copilot_fails()
    {
        using var crm = new CrmFactory();
        crm.Copilot.FailFirst.Enqueue(HttpStatusCode.ServiceUnavailable);
        var api = crm.CreateApiClient();

        await api.PostAsJsonAsync($"/api/cases/{Case}/emails", new { from = "a@b.test", body = "Hello" });

        var hook = await crm.Copilot.NextAsync(seconds: 30);
        AssertSigned(hook);
        Assert.Equal(2, crm.Copilot.Calls);
    }

    [Fact]
    public async Task Staff_page_is_served_and_its_session_can_use_the_api()
    {
        using var crm = new CrmFactory();
        var browser = crm.CreateClient(); // keeps cookies, no API key

        var page = await browser.GetAsync("/");
        Assert.Contains("Verification cases", await page.Content.ReadAsStringAsync());
        Assert.Equal(HttpStatusCode.OK, (await browser.GetAsync("/api/cases")).StatusCode);
    }

    static void AssertSigned(CapturedRequest request)
    {
        var expected = "sha256=" + Convert.ToHexString(
            HMACSHA256.HashData(Encoding.UTF8.GetBytes(CrmFactory.Secret), request.Body)).ToLowerInvariant();
        Assert.Equal(expected, request.Headers["X-Signature"]);
        Assert.False(string.IsNullOrEmpty(request.Headers["X-Event-Id"]));
        Assert.True(long.TryParse(request.Headers["X-Timestamp"], out _));
    }
}
