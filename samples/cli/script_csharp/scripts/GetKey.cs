// Print KEY from the demo JSON file, or "unset". Used as a stage's check.
using System.Text.Json.Nodes;

var key = args[0];
var path = Environment.GetEnvironmentVariable("ASTROMECH_PARAMETER_PATH") ?? "script-demo.json";
var value = File.Exists(path) ? JsonNode.Parse(File.ReadAllText(path))?[key]?.GetValue<string>() : null;
Console.WriteLine(value ?? "unset");
