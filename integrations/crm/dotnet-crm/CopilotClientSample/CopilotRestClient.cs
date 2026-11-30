using System.Net.Http.Json;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace CopilotClientSample;

// A small typed client for the Copilot's REST API, written by hand for this sample.
// In production, generate it from the Copilot's OpenAPI document instead (same shape, every endpoint):
//   Kiota:  kiota generate -l CSharp -d http://localhost:8000/openapi.json -c CopilotApiClient -n Copilot.Client -o Generated
//   NSwag:  nswag openapi2csclient /input:http://localhost:8000/openapi.json /classname:CopilotClient /namespace:Copilot.Client /output:Generated/CopilotClient.cs

public record CopilotCase(
    [property: JsonPropertyName("case_id")] string CaseId,
    [property: JsonPropertyName("holder_name_en")] string? HolderNameEn,
    [property: JsonPropertyName("holder_name_ar")] string? HolderNameAr,
    [property: JsonPropertyName("institution_id")] string? InstitutionId,
    [property: JsonPropertyName("status")] string? Status);

public class CopilotRestClient(HttpClient http)
{
    static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web);

    public async Task<JsonElement> MetaAsync(CancellationToken ct = default) =>
        await http.GetFromJsonAsync<JsonElement>("v1/meta", Json, ct);

    public async Task<List<CopilotCase>> CasesAsync(int limit = 5, CancellationToken ct = default) =>
        await http.GetFromJsonAsync<List<CopilotCase>>($"v1/cases?limit={limit}", Json, ct) ?? new();

    public async Task<JsonElement> CaseAsync(string caseId, CancellationToken ct = default) =>
        await http.GetFromJsonAsync<JsonElement>($"v1/cases/{Uri.EscapeDataString(caseId)}", Json, ct);

    public async Task<JsonElement> ChaseDueAsync(CancellationToken ct = default) =>
        await http.GetFromJsonAsync<JsonElement>("v1/chase/due", Json, ct);
}
