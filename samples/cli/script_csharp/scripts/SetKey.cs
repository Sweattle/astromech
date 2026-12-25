// Set KEY in the demo JSON file to VALUE (or to the run's `value` parameter).
//   dotnet run --file SetKey.cs -- KEY [VALUE]
// The file is the run's `path` parameter (default script-demo.json).
using System.Text.Json;
using System.Text.Json.Nodes;

var key = args[0];
var value = args.Length > 1 ? args[1]
    : Environment.GetEnvironmentVariable("ASTROMECH_PARAMETER_VALUE") ?? "on";
var path = Environment.GetEnvironmentVariable("ASTROMECH_PARAMETER_PATH") ?? "script-demo.json";

var data = File.Exists(path)
    ? JsonNode.Parse(File.ReadAllText(path))!.AsObject()
    : new JsonObject();
data[key] = value;
File.WriteAllText(path, data.ToJsonString(new JsonSerializerOptions { WriteIndented = true }));
Console.WriteLine($"{path}: {key} = {value} (run {Environment.GetEnvironmentVariable("ASTROMECH_RUN_ID")})");
