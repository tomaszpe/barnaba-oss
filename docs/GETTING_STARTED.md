# Installing Barnaba OSS 2.0

This guide takes a church operator from the tagged public sources to a live translation
on a phone. You will use your own Azure subscription, provider accounts, registry, PIN
and broadcaster password. Fresh installs use a dedicated Container Apps environment.

The screenshots illustrate the operator and listener workflow using a sample congregation.
Supply your own values. See [upgrading an existing installation](#10-upgrade-and-rollback)
if you already run Barnaba.

## Contents

1. [What you will run](#1-what-you-will-run)
2. [Before you start](#2-before-you-start)
3. [Deploy to Azure](#3-deploy-to-azure)
4. [Start Barnaba](#4-start-barnaba)
5. [Broadcast a sermon](#5-broadcast-a-sermon)
6. [Connect listeners](#6-connect-listeners)
7. [Stop Barnaba](#7-stop-barnaba)
8. [Change the broadcaster password](#8-change-the-broadcaster-password)
9. [Troubleshooting](#9-troubleshooting)
10. [Upgrade and rollback](#10-upgrade-and-rollback)

## 1. What you will run

Barnaba runs as three Azure Container Apps:

| App | What it does | When it runs |
|---|---|---|
| **Control panel** (`<prefix>-control`) | The operator's web page. Starts and stops the other two apps, shows the QR code and PIN for listeners, and sends the preacher's audio. It also serves the listener app and saves the problems that listeners report. | Always |
| **Gateway** (`<prefix>-gateway`) | Receives the audio, sends the recognised text for translation and speech, and delivers translated speech to listeners' phones. | Only during a service |
| **Whisper** (`<prefix>-whisper`) | Speech recognition for Swiss German on an NVIDIA A100 GPU. | Only during a service |

The operator's browser sends microphone audio to the gateway. Whisper recognises the
source speech. The gateway sends text to GPT-4.1 and synthesises the translated speech
for the languages currently selected by listeners. Azure Speech supplies the standard
voices. Tigrinya requires the optional noncommercial MMS model in the gateway.

## 2. Before you start

The reference configuration is intended for noncommercial use. Review the [model licenses and requirements for commercial deployments](../README.md#third-party-models-and-services) before provisioning Azure.

- Use Git, PowerShell 7, Azure CLI with Bicep, and the Container Apps extension. ACR
  builds directly from public source. You do not need a local GPU or Docker.
- Choose a subscription and a resource group where you can create resources and
  assign roles. Also allow Azure Deployment Scripts to create temporary container
  instances and storage for its post-deployment stop operation.
- In that subscription [create an Azure OpenAI resource and deploy GPT-4.1](https://learn.microsoft.com/en-us/azure/ai-foundry/openai/how-to/create-resource).
  Version 2.0 uses model version `2025-04-14`. The deployment name defaults to
  `gpt-4.1`; configure `translationDeployment` if you assigned a different name.
  Record the account name, resource group, resource endpoint (for example
  `https://<account>.openai.azure.com`, without a deployment path or trailing slash) and key. Optional features
  such as optical character recognition of sermon preparation material and semantic
  matching can use deployments named `gpt-4.1-mini` and `text-embedding-3-large` on
  the configured endpoint. Create both deployments to use these features during a service.
- [Create a Speech resource](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/overview#try-the-speech-service).
  Record its account name, resource group, region and key. Choose a region offering
  the voices you need.
- For compute, choose a [region with the A100 consumption profile](https://learn.microsoft.com/en-us/azure/container-apps/gpu-serverless-overview).
  Regional support and allocation in your particular environment are separate checks.
  After creating the foundation, verify its **Managed Environment Consumption NCA100
  GPUs** quota in step 3.2. Azure may require a quota request.
- Prepare a broadcast laptop with a microphone (or mixing-desk input), Chrome or Edge,
  and at least one listener's phone with headphones.

For capacity planning, the earlier reference configuration measured peaks of 123,000
tokens/minute with four languages selected, and 428,000 with twelve. These are
historical measurements. Start your capacity check at **50,000 tokens/minute per active
language** and measure the 2.0 workload in your installation. The preflight script
reads the actual token rate limit. Model availability and quota depend on your
subscription and region.

### Churches and organisations in Switzerland

For Swiss processing requirements, choose the Azure Speech region and OpenAI deployment
type accordingly. Global Standard may route processing outside the resource's region.
The reference installation keeps the three applications in one Container Apps
environment with an A100. The operator can select a different region for the models
and speech services. Check the resource locations and terms before sending sermon audio.

## 3. Deploy to Azure

All commands below are PowerShell. Replace everything in `<angle brackets>`.

### 3.1 Sign in and check the GPU profile

```powershell
git clone --branch v2.0.0 --single-branch https://github.com/tomaszpe/barnaba-oss.git
Set-Location barnaba-oss
az login
az account set --subscription <your-subscription-id>
az extension add --name containerapp --upgrade
az bicep version

$region = 'swedencentral'
$checks = @{
  SubscriptionId = '<your-subscription-id>'
  Location = $region
  OpenAiResourceGroup = '<openai-resource-group>'
  OpenAiAccount = '<openai-account>'
  TranslationDeployment = 'gpt-4.1'
  MinimumTpm = 50000
  SpeechResourceGroup = '<speech-resource-group>'
  SpeechAccount = '<speech-account>'
  SpeechRegion = '<speech-region>'
}
./infra/azure/preflight.ps1 @checks
```

Adjust `MinimumTpm` for the languages you expect to use. The script reads Azure
management metadata without invoking a model or reading keys. If a new subscription
reports an unregistered resource provider, register the named provider in **Subscriptions
→ Resource providers**, wait for registration, then rerun the check.

### 3.2 Create the foundation

The foundation contains the container registry, the Container Apps environment with the
A100 profile, a file share that caches the speech model, a file share for listener
reports, and the managed identities.

```powershell
az group create --name barnaba-oss-rg --location $region `
  --tags project=barnaba environment=dev owner=<your-name> managed-by=bicep system=oss-reference
az deployment group create `
  --resource-group barnaba-oss-rg `
  --template-file infra/azure/foundation.bicep `
  --parameters location=$region prefix=barnaba acrName=<globally-unique-acr-name> ownerTag=<your-name> environmentTag=dev
```

Before building, check the quota on the environment that will run Whisper:

```powershell
./infra/azure/preflight.ps1 @checks -EnvironmentResourceGroup barnaba-oss-rg -EnvironmentName barnaba-env
```

If no free consumption A100 is available, request an increase on the environment's
[Quota page](https://learn.microsoft.com/en-us/azure/container-apps/quotas). Resume
once the check succeeds. Creating a foundation provisions billable resources even if
the GPU apps have not been deployed.

### 3.3 Build the images

Azure Container Registry builds all images from this repository. The image tag is the
full Git commit, and the script refuses to run if you have uncommitted changes.

```powershell
$sha = git rev-parse HEAD
./infra/azure/build-images.ps1 -AcrName <globally-unique-acr-name> -ImageTag $sha
```

For the optional Tigrinya voice, add `-AcceptMmsNonCommercial` to the build command.
This builds one extra CPU image with [Meta's Tigrinya weights](https://huggingface.co/facebook/mms-tts-tir)
at revision `cd216946d4d313dc9083f492d9e7dba151dbd90e` under **CC BY-NC 4.0**.
Enable it at deployment only if you built it and your use complies with those terms.

### 3.4 Fill in the parameters file

Copy the example **outside** the repository, so that your keys never end up in Git:

```powershell
New-Item -ItemType Directory -Force C:\secure
Copy-Item infra/azure/parameters.example.json C:\secure\barnaba.parameters.json
notepad C:\secure\barnaba.parameters.json
```

Change these values:

| Parameter | Value |
|---|---|
| `prefix` | `barnaba` — the same prefix you used for the foundation |
| `environmentName` | `barnaba-env` |
| `acrName` | your registry name from step 3.2 |
| `ownerTag` | your name, as in step 3.2 |
| `imageTag` | the output of `git rev-parse HEAD` |
| `azureOpenAiEndpoint`, `azureOpenAiKey` | from your Azure OpenAI resource |
| `azureSpeechRegion`, `azureSpeechKey` | from your Azure Speech resource |
| `accessPin` | six digits that listeners type to join, choose your own PIN |
| `broadcasterPassword` | create a unique password of at least 13 characters and save it in your password manager |
| `translationDeployment` | deployment name checked in step 3.1 |
| `enableMmsTigrinya` | `false` by default; set to `true` when you built the optional voice |
| `churchesConfigJson` | your congregations as a JSON text, see below |
| `location` | your region from step 3.1 |

`churchesConfigJson` is a list of congregations written as one line of text. Each entry
needs an `id` (lower-case letters, digits and hyphens) and a display `name`:

```json
"churchesConfigJson": { "value": "[{\"id\":\"my-church\",\"name\":\"My Church\"}]" }
```

### 3.5 Deploy the apps

```powershell
az deployment group create `
  --resource-group barnaba-oss-rg `
  --name barnaba-apps `
  --template-file infra/azure/apps.bicep `
  --parameters '@C:\secure\barnaba.parameters.json'
```

Read the addresses of your apps:

```powershell
az deployment group show --resource-group barnaba-oss-rg --name barnaba-apps `
  --query properties.outputs --output json
```

`controlPlaneUrl` is the address you need. The operator's page is
**`<controlPlaneUrl>/admin.html`**. Keep that address private.

The deployment leaves Whisper and the gateway stopped, so the GPU costs nothing until you
start Barnaba. Check it:

```powershell
az containerapp list --resource-group barnaba-oss-rg `
  --query "[].{name:name, state:properties.runningStatus}" --output table
```

`barnaba-control` shows `Running`, `barnaba-whisper` and `barnaba-gateway` show `Stopped`.
If either of the two shows `Running`, open the control panel and stop it as in
[section 7](#7-stop-barnaba).

## 4. Start Barnaba

Start about 15 minutes before the sermon. The GPU start alone can take up to 12 minutes.

**1. Open the control panel** at `<controlPlaneUrl>/admin.html` in Chrome or Edge on the
broadcasting laptop. Choose your congregation and the audio source:

- **Microphone** — the laptop's microphone or a USB microphone.
- **Line-In / Dante** — audio from the mixing desk or a Dante network.

![Control panel before the start](images/getting-started/01-control-panel.png)

**2. Click START BARNABA** and type the unique broadcaster password you set in step 3.4. If you mistype it, see the first row of
[Troubleshooting](#9-troubleshooting).

![Password prompt](images/getting-started/02-password.png)

**3. Wait.** The panel starts Whisper on the GPU, loads the speech model and then starts
the gateway. The line under the progress bar shows what is happening and how long it has
been waiting. Keep the page open.

![System starting](images/getting-started/03-starting.png)

**4. Barnaba is ready** when the button shows **BARNABA ACTIVE**. On the right you see the
QR code, the PIN and the direct link for listeners.

![System running, with QR code and PIN for listeners](images/getting-started/04-running.png)

## 5. Broadcast a sermon

Scroll down the right-hand side of the control panel.

![Sermon preparation, broadcaster connection and speech recognition](images/getting-started/05-broadcast.png)

- **Sermon Preparation** (optional). Upload the sermon notes as `.txt`, `.md`, `.jpg` or
  `.png`. The translation uses them only to choose names and theological terms; it does not
  add content from the notes.
- **Broadcaster** connects by itself and shows **Connected**.
- **Speech Recognition** shows **Whisper ready**. When the sermon begins, click
  **Start Recording** and allow microphone access. The recognised German text appears in
  the box. Click **Stop** when the sermon ends.
- **Record Session** (optional) saves the translated speech for the languages you pick
  into a folder on the laptop.

## 6. Connect listeners

Show the QR code on a screen, or read out the PIN. Listeners do this on their phone:

| 1. Choose a language | 2. Read the tips | 3. Choose the church |
|:---:|:---:|:---:|
| <img src="images/getting-started/07-listener-language.png" width="240" alt="Language choice"> | <img src="images/getting-started/08-listener-how-it-works.png" width="240" alt="How it works"> | <img src="images/getting-started/09-listener-church.png" width="240" alt="Church choice"> |

| 4. Enter the PIN | 5. Listen |
|:---:|:---:|
| <img src="images/getting-started/10-listener-pin.png" width="240" alt="PIN entry"> | <img src="images/getting-started/11-listener-listening.png" width="240" alt="Listening screen"> |

Listeners who scan the QR code with the phone camera skip steps 1–3 and go straight to
the PIN. On the last screen they can switch the language and the voice at any time. Tell them to keep the
app open and the screen unlocked: switching to another app or locking the phone stops
the translation.

The blue button at the right edge of the listening screen opens **Report an issue**:
*Wrong word*, *Pause too long*, *Translation is falling behind* or *Other*. **Send
feedback** in the menu (☰) takes a longer comment and, if the listener wants a reply, an
email address. The control panel saves the reports in the `listener-feedback` file share
of the storage account from step 3.2. Only people who have access to that storage account
can read them.

## 7. Stop Barnaba

After the service click **STOP BARNABA** and confirm. This stops Whisper and the gateway
and disconnects all listeners. The control panel keeps running, so you can start again
next time.

![Stop confirmation](images/getting-started/06-stop.png)

The GPU is billed while Whisper runs, so check afterwards that both apps are stopped:

```powershell
az containerapp list --resource-group barnaba-oss-rg `
  --query "[].{name:name, state:properties.runningStatus}" --output table
```

## 8. Change the broadcaster password

New broadcaster and listener tokens have a 21-day lifetime. Existing tokens keep their
original expiry. Restarting the control panel can end its in-memory control session
earlier. To rotate the broadcaster password, schedule a break between services.

**1. Choose a new password** of at least 13 characters that you do not use anywhere else.

**2. Write it into your parameters file** (`broadcasterPassword` in
`C:\secure\barnaba.parameters.json`) and deploy again with the same command as in
[step 3.5](#35-deploy-the-apps).

**3. Restart the control panel**, so that it reads the new password. A changed secret
does not reach an app that is already running until it restarts.

```powershell
$rg = 'barnaba-oss-rg'
$app = 'barnaba-control'
$revision = az containerapp show --resource-group $rg --name $app `
  --query properties.latestRevisionName --output tsv
az containerapp revision restart --resource-group $rg --name $app --revision $revision
```

The gateway reads the new password the next time it starts. If Barnaba is running right
now, stop it and start it again.

**4. Check the result.** Reload the control panel and start Barnaba with the new password.
Then reload again and try the old one: it must no longer work.

Good to know:

- Listeners who were connected must enter the PIN again. Their session key is derived from
  the password and the PIN.
- You change the listener PIN (`accessPin`) the same way.
- If you use `infra/azure/smoke-test.ps1`, set `$env:BROADCASTER_PASSWORD` to the new
  password.

## 9. Troubleshooting

| What you see | What it means and what to do |
|---|---|
| `Control login failed: Invalid password` | The password was wrong. Click **START BARNABA** again and type it once more. If you have just changed the password, check that you restarted the control panel (step 8.3). |
| `Control login failed: Too many requests. Please try again later.` | The control panel accepts at most 10 requests per minute from one address. Wait one minute and try again. |
| `Quick Start failed: Waiting for Whisper Azure readiness and model warm-up timed out after 720s` | Azure did not provide a GPU within 12 minutes. Check your A100 quota for the region and try again. |
| Long silences and missing sentences; the gateway log shows `Translation provider rate limit` or `circuit is open` | The `gpt-4.1` deployment has too few tokens per minute for the number of languages being listened to. Raise its capacity as in section 2 (50,000 TPM per language). |
| The congregation list is empty | `churchesConfigJson` is missing or not valid JSON. Fix it as in step 3.4 and deploy again. |
| Listeners do not see the congregation | The broadcaster is not connected. Check that the **Broadcaster** section shows **Connected**. |

The complete technical procedure, the security boundaries and the smoke test are in
[infra/azure/README.md](../infra/azure/README.md).

## 10. Upgrade and rollback

1. Stop recording and use **Stop Barnaba**. Save your current release commit, deployed
   image tags, parameter files and the names of your existing Azure Files shares.
   Keep a private backup of configuration and any feedback data you need.
2. From a clean clone fetch and check out `v2.0.0`. Repeat the model and environment
   checks in steps 3.1–3.2 against the existing resources. Keep the same subscription,
   location, prefix, registry, environment and resource group.
3. Follow step 3.3 to build all images under the new commit SHA. Copy your private
   parameter file, replace `imageTag`, and merge the fields from the 2.0 example.
   Preserve your congregation IDs and existing secrets. If you still use a password
   distributed with an older release, rotate it before reopening the panel.
4. Preview changes with `az deployment group what-if` using the same group, template
   and private parameter file as step 3.5. Review unexpected replacements of identities,
   storage or app names before applying. Apply the templates and confirm the actual
   app states in Azure, then go through the operator workflow in sections 4–7.
5. To roll back, stop the service, check out the previous commit and redeploy that
   version's app template with its saved private parameters and prior image tags.
   Keep both sets of registry images and preserve the shared storage during rollback.
