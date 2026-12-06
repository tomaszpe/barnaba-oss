[CmdletBinding()]
param(
    [Parameter(Mandatory)][string] $SubscriptionId,
    [Parameter(Mandatory)][string] $Location,
    [Parameter(Mandatory)][string] $OpenAiResourceGroup,
    [Parameter(Mandatory)][string] $OpenAiAccount,
    [Parameter(Mandatory)][string] $SpeechResourceGroup,
    [Parameter(Mandatory)][string] $SpeechAccount,
    [Parameter(Mandatory)][string] $SpeechRegion,
    [string] $TranslationDeployment = 'gpt-4.1',
    [ValidateRange(1,2147483647)][int] $MinimumTpm = 50000,
    [string] $EnvironmentResourceGroup,
    [string] $EnvironmentName
)
$ErrorActionPreference = 'Stop'

function Read-AzureJson([string[]] $Arguments) {
    $result = & az @Arguments --subscription $SubscriptionId --only-show-errors --output json
    if ($LASTEXITCODE -ne 0) { throw "Azure read failed: az $($Arguments -join ' ')" }
    return ($result | Out-String | ConvertFrom-Json)
}

if ([bool]$EnvironmentName -ne [bool]$EnvironmentResourceGroup) {
    throw 'Supply both EnvironmentResourceGroup and EnvironmentName to check the environment quota.'
}
$profiles = Read-AzureJson @('containerapp','env','workload-profile','list-supported','--location',$Location)
if ($profiles.PSObject.Properties.Name -contains 'value') { $profiles = $profiles.value }
if (-not ($profiles | Where-Object {
    $_.name -eq 'Consumption-GPU-NC24-A100' -or $_.properties.displayName -eq 'Consumption-GPU-NC24-A100'
})) {
    throw "The Consumption-GPU-NC24-A100 profile is unavailable in $Location."
}

$deployment = Read-AzureJson @('cognitiveservices','account','deployment','show','-g',$OpenAiResourceGroup,
    '-n',$OpenAiAccount,'--deployment-name',$TranslationDeployment)
$model = $deployment.properties.model
if ($deployment.properties.provisioningState -ne 'Succeeded' -or
    $model.name -ne 'gpt-4.1' -or $model.version -ne '2025-04-14') {
    throw "Live translation requires an active GPT-4.1 deployment, version 2025-04-14. Checked $TranslationDeployment."
}
$perMinute = @($deployment.properties.rateLimits | Where-Object { $_.key -eq 'token' -and $_.renewalPeriod -eq 60 })
if ($perMinute.Count -ne 1 -or $perMinute[0].count -lt $MinimumTpm) {
    throw "Azure did not report at least $MinimumTpm tokens per minute for $TranslationDeployment."
}
$speech = Read-AzureJson @('cognitiveservices','account','show','-g',$SpeechResourceGroup,'-n',$SpeechAccount)
if ($speech.kind -notin @('SpeechServices','AIServices','CognitiveServices') -or
    $speech.properties.provisioningState -ne 'Succeeded' -or $speech.location -ne $SpeechRegion) {
    throw "Check the Speech account kind, provisioning state and region ($SpeechRegion)."
}
Write-Host "Found A100 profile in $Location, GPT-4.1 $($model.version) ($($perMinute[0].count) TPM), Speech in $SpeechRegion."
if ($EnvironmentName) {
    $usage = Read-AzureJson @('containerapp','env','list-usages','-g',$EnvironmentResourceGroup,'-n',$EnvironmentName)
    if ($usage.PSObject.Properties.Name -contains 'value') { $usage = $usage.value }
    $quota = @($usage | Where-Object {
        $label = "$($_.name.value) $($_.name.localizedValue)" -replace '[^a-zA-Z0-9]',''
        $label -match 'Consumption.*A100'
    })
    if ($quota.Count -ne 1 -or $null -eq $quota[0].limit -or $null -eq $quota[0].currentValue -or
        ($quota[0].limit - $quota[0].currentValue) -lt 1) {
        throw "One free Managed Environment Consumption NCA100 GPU is required in $EnvironmentName. Check the environment Quota page."
    }
    Write-Host "Environment $EnvironmentName has $($quota[0].limit - $quota[0].currentValue) free consumption A100 GPU(s)."
} else {
    Write-Host 'After creating the foundation, rerun with EnvironmentResourceGroup and EnvironmentName to verify the GPU quota.'
}
