# outputs.tf: what run.sh wrote to AZ_SCRIPTS_OUTPUT_PATH, the same outputs
# as the two templates. The pipeline reads them (`terraform output -json`) to
# decide what to do next. They only exist when the script exits 0, which it
# does for done, waiting for approval, and paused; otherwise apply fails.

locals {
  # The script's outputs object, or an empty one if Azure returned none.
  script_outputs = try(azapi_resource.failover.output.properties.outputs, {})
}

output "outcome" {
  description = "succeeded, waiting-for-approval or paused."
  value       = try(local.script_outputs.outcome, "")
}

output "exitCode" {
  description = "The astromech run exit code: 0, 2 or 6."
  value       = try(local.script_outputs.exitCode, "")
}

output "stage" {
  description = "The stage the run stopped at, if any."
  value       = try(local.script_outputs.stage, "")
}

output "runId" {
  description = "The Astromech run id."
  value       = try(local.script_outputs.runId, "")
}

output "logBlob" {
  description = "Where this rerun's full log is in the storage container."
  value       = try(local.script_outputs.logBlob, "")
}

output "scriptName" {
  description = "Name of the deploymentScript resource (the pipeline reads its log by this name)."
  value       = local.script_name
}
