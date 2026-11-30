using System.Text.Json;
using CopilotClientSample;
using ModelContextProtocol.Client;
using ModelContextProtocol.Protocol;

// How the company's own .NET code / agent framework can use the Verification Copilot, two ways:
//   rest  typed HttpClient over the Copilot's REST API (generate it from /openapi.json in production)
//   mcp   the official C# MCP SDK: list the Copilot's tools and call them over streamable HTTP
//
//   dotnet run --project CopilotClientSample -- rest [--copilot http://localhost:8000] [--case EV-2026-0001] [--demo-session abc12345]
//   dotnet run --project CopilotClientSample -- mcp  [--mcp http://127.0.0.1:8765/mcp] [--query "Layla Mansour"]

var mode = args.FirstOrDefault() ?? "help";
string Opt(string name, string fallback)
{
    var i = Array.IndexOf(args, name);
    return i >= 0 && i + 1 < args.Length ? args[i + 1] : fallback;
}
var pretty = new JsonSerializerOptions { WriteIndented = true, Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping };

switch (mode)
{
    case "rest":
    {
        var http = new HttpClient { BaseAddress = new Uri(Opt("--copilot", "http://localhost:8000").TrimEnd('/') + "/") };
        // In demo mode the Copilot isolates visitors by this header; outside demo mode it is ignored.
        http.DefaultRequestHeaders.Add("X-Demo-Session", Opt("--demo-session", "dotnet-sample"));
        var copilot = new CopilotRestClient(http);

        Console.WriteLine("== GET /v1/meta");
        Console.WriteLine(JsonSerializer.Serialize(await copilot.MetaAsync(), pretty));
        Console.WriteLine("== GET /v1/cases?limit=5");
        foreach (var c in await copilot.CasesAsync(5))
            Console.WriteLine($"  {c.CaseId}  {c.HolderNameEn} / {c.HolderNameAr}  {c.InstitutionId}  [{c.Status}]");
        var caseId = Opt("--case", "EV-2026-0001");
        Console.WriteLine($"== GET /v1/cases/{caseId} (status and timeline)");
        var one = await copilot.CaseAsync(caseId);
        Console.WriteLine($"  status: {one.GetProperty("status")}, timeline entries: {one.GetProperty("timeline").GetArrayLength()}");
        break;
    }

    case "mcp":
    {
        var transport = new HttpClientTransport(new HttpClientTransportOptions
        {
            Endpoint = new Uri(Opt("--mcp", "http://127.0.0.1:8765/mcp")),
            TransportMode = HttpTransportMode.StreamableHttp,
            Name = "eduverify",
        });
        await using var client = await McpClient.CreateAsync(transport);

        Console.WriteLine("== MCP tools");
        var tools = await client.ListToolsAsync();
        foreach (var tool in tools)
            Console.WriteLine($"  {tool.Name}: {tool.Description?.ReplaceLineEndings(" ").Split(". ")[0]}");

        // The tools are also Microsoft.Extensions.AI functions (McpClientTool : AIFunction), so an agent built on
        // Semantic Kernel or Microsoft.Extensions.AI can hand `tools` straight to its chat client.
        var query = Opt("--query", "Layla Mansour");
        Console.WriteLine($"== call find_case(\"{query}\")");
        var result = await client.CallToolAsync("find_case", new Dictionary<string, object?> { ["query"] = query });
        foreach (var block in result.Content.OfType<TextContentBlock>())
            Console.WriteLine(block.Text);
        break;
    }

    default:
        Console.WriteLine("usage: CopilotClientSample rest [--copilot URL] [--case ID] [--demo-session ID]");
        Console.WriteLine("       CopilotClientSample mcp  [--mcp URL] [--query TEXT]");
        break;
}
