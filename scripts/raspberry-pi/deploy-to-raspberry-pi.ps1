#requires -Version 7.0
param(
    [Parameter()]
    [string]$Pi = "",

    [Parameter()]
    [string]$Target = "",

    [Parameter()]
    [string]$ManifestPath = (Join-Path $PSScriptRoot "deploy-manifest.json"),

    [Parameter()]
    [string[]]$Component,

    [Parameter()]
    [switch]$Force,

    [Parameter()]
    [switch]$DryRun,

    [Parameter()]
    [switch]$SkipEnv
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RemoteStateFileName = ".deploy-state.json"

function ConvertTo-GlobRegex {
    param([Parameter(Mandatory)][string]$Pattern)

    $normalized = $Pattern -replace '\\', '/'
    $escaped = [Regex]::Escape($normalized)
    $escaped = $escaped -replace '/\\\*\\\*/', '(?:/|/.*/)'
    $escaped = $escaped -replace '/\\\*\\\*$', '/.*'
    $escaped = $escaped -replace '\\\*\\\*', '.*'
    $escaped = $escaped -replace '\\\*', '[^/]*'
    return "^$escaped$"
}

function Test-ManifestPathMatch {
    param(
        [Parameter(Mandatory)][string]$RelativePath,
        [Parameter(Mandatory)][string[]]$Patterns
    )

    $normalizedPath = $RelativePath -replace '\\', '/'
    foreach ($pattern in $Patterns) {
        if ($normalizedPath -match (ConvertTo-GlobRegex -Pattern $pattern)) {
            return $true
        }
    }
    return $false
}

function Sort-OrdinalUnique {
    param([string[]]$Items = @())

    $set = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::Ordinal)
    foreach ($item in $Items) {
        if (-not [string]::IsNullOrWhiteSpace($item)) {
            [void]$set.Add($item)
        }
    }
    $array = [string[]]::new($set.Count)
    $set.CopyTo($array)
    [System.Array]::Sort($array, [System.StringComparer]::Ordinal)
    return ,$array
}

function Get-TextSha256Hex {
    param([Parameter(Mandatory)][AllowEmptyString()][string]$Text)

    $bytes = [System.Text.Encoding]::UTF8.GetBytes($Text)
    $hash = [System.Security.Cryptography.SHA256]::HashData($bytes)
    return ([Convert]::ToHexString($hash)).ToLowerInvariant()
}

function Get-FileSha256Hex {
    param([Parameter(Mandatory)][string]$Path)

    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

function Read-DotEnvMap {
    param([Parameter(Mandatory)][string]$Path)

    $map = @{}
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return $map
    }
    foreach ($line in Get-Content -LiteralPath $Path -Encoding UTF8) {
        $stripped = $line.Trim()
        if (-not $stripped -or $stripped.StartsWith("#") -or -not $stripped.Contains("=")) {
            continue
        }
        $idx = $stripped.IndexOf("=")
        $key = $stripped.Substring(0, $idx).Trim()
        $val = $stripped.Substring($idx + 1).Trim()
        if ($val.Length -ge 2 -and ($val[0] -eq $val[$val.Length - 1]) -and ($val[0] -eq "'" -or $val[0] -eq '"')) {
            $val = $val.Substring(1, $val.Length - 2)
        }
        if ($key) {
            $map[$key] = $val
        }
    }
    return $map
}

function Resolve-DeploySetting {
    param(
        [AllowEmptyString()][string]$ExplicitValue,
        [Parameter(Mandatory)][string]$EnvKey,
        [Parameter(Mandatory)][hashtable]$DotEnvMap,
        [Parameter(Mandatory)][string]$MissingMessage
    )

    if (-not [string]::IsNullOrWhiteSpace($ExplicitValue)) {
        return $ExplicitValue.Trim()
    }
    $processValue = [Environment]::GetEnvironmentVariable($EnvKey)
    if (-not [string]::IsNullOrWhiteSpace($processValue)) {
        return $processValue.Trim()
    }
    if ($DotEnvMap.ContainsKey($EnvKey) -and -not [string]::IsNullOrWhiteSpace([string]$DotEnvMap[$EnvKey])) {
        return ([string]$DotEnvMap[$EnvKey]).Trim()
    }
    throw $MissingMessage
}

function Get-ComponentUnitName {
    param([Parameter(Mandatory)][hashtable]$Definition)

    if ($Definition.ContainsKey("timer") -and $Definition["timer"]) {
        return [string]$Definition["timer"]
    }
    return [string]$Definition["service"]
}

function Get-ComponentSnapshot {
    param(
        [Parameter(Mandatory)][string]$GitRoot,
        [Parameter(Mandatory)][string[]]$RepoFiles,
        [Parameter(Mandatory)][string[]]$Patterns,
        [Parameter(Mandatory)][string]$UnitName,
        [string[]]$EnvKeys = @(),
        [hashtable]$EnvMap = @{},
        [switch]$IncludeEnv
    )

    $matchedRaw = @(
        $RepoFiles |
            Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
            ForEach-Object { $_ -replace '\\', '/' } |
            Where-Object { Test-ManifestPathMatch -RelativePath $_ -Patterns $Patterns }
    )
    $matched = Sort-OrdinalUnique -Items $matchedRaw

    $digestLines = [System.Collections.Generic.List[string]]::new()
    foreach ($relPath in $matched) {
        $fullPath = Join-Path $GitRoot $relPath
        $sha = Get-FileSha256Hex -Path $fullPath
        $digestLines.Add("$sha  $relPath")
    }

    $sortedEnvKeys = if ($IncludeEnv -and $EnvKeys.Count -gt 0) {
        Sort-OrdinalUnique -Items $EnvKeys
    } else {
        @()
    }
    foreach ($key in $sortedEnvKeys) {
        if ($EnvMap.ContainsKey($key)) {
            $valHash = Get-TextSha256Hex -Text $EnvMap[$key]
            $digestLines.Add("env:$key=$valHash")
        } else {
            $digestLines.Add("env:$key=MISSING")
        }
    }

    return @{
        hash    = Get-TextSha256Hex -Text ($digestLines -join "`n")
        paths   = $matched
        envKeys = $sortedEnvKeys
        unit    = $UnitName
    }
}

function Read-RemoteComponentInfo {
    param(
        [Parameter(Mandatory)][string]$RemoteHost,
        [Parameter(Mandatory)][string]$RemoteTarget,
        [Parameter(Mandatory)][string]$StateFileName,
        [Parameter(Mandatory)][hashtable]$LocalSnapshots
    )

    $payload = @{
        target     = $RemoteTarget
        stateFile  = $StateFileName
        components = @{}
    }
    foreach ($name in $LocalSnapshots.Keys) {
        $payload["components"][$name] = @{
            paths   = @($LocalSnapshots[$name]["paths"])
            envKeys = @($LocalSnapshots[$name]["envKeys"])
            unit    = [string]$LocalSnapshots[$name]["unit"]
        }
    }
    $requestJson = $payload | ConvertTo-Json -Depth 6 -Compress

    $pythonScript = @'
import hashlib, json, pathlib, shutil, subprocess, sys

def read_dotenv(path):
    result = {}
    if not path.is_file():
        return result
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            result[k] = v
    return result

def check_unit(unit_name):
    if not unit_name or not shutil.which("systemctl"):
        return {"installed": False, "active": False}
    installed = subprocess.run(
        ["systemctl", "cat", unit_name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    ).returncode == 0
    active = installed and subprocess.run(
        ["systemctl", "is-active", "--quiet", unit_name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    ).returncode == 0
    return {"installed": installed, "active": active}

req = json.load(sys.stdin)
root = pathlib.Path(req["target"])
pyproject_path = root / "pyproject.toml"
result = {
    "targetExists": root.is_dir(),
    "venvExists": (root / ".venv" / "bin" / "python").is_file(),
    "pyprojectHash": hashlib.sha256(pyproject_path.read_bytes()).hexdigest() if pyproject_path.is_file() else None,
    "sourceRevision": None,
    "state": {"components": {}},
    "hashes": {},
    "units": {},
}

for name, spec in req["components"].items():
    result["units"][name] = check_unit(spec.get("unit"))

if root.is_dir():
    rev_file = root / ".source-revision"
    if rev_file.is_file():
        result["sourceRevision"] = rev_file.read_text(encoding="utf-8", errors="replace").strip() or None

    state_file = root / req["stateFile"]
    if state_file.is_file():
        try:
            loaded = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                if not isinstance(loaded.get("components"), dict):
                    loaded["components"] = {}
                result["state"] = loaded
        except (OSError, json.JSONDecodeError):
            pass

    env_map = read_dotenv(root / ".env")
    for name, spec in req["components"].items():
        paths = spec["paths"]
        env_keys = spec["envKeys"]
        lines = []
        any_exists = False
        for rel in sorted(set(paths)):
            p = root / rel
            if p.is_file():
                any_exists = True
                h = hashlib.sha256(p.read_bytes()).hexdigest()
                lines.append(f"{h}  {rel}")
            else:
                lines.append(f"MISSING  {rel}")
        for key in sorted(set(env_keys)):
            if key in env_map:
                any_exists = True
                vh = hashlib.sha256(env_map[key].encode("utf-8")).hexdigest()
                lines.append(f"env:{key}={vh}")
            else:
                lines.append(f"env:{key}=MISSING")
        if any_exists:
            result["hashes"][name] = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()
        else:
            result["hashes"][name] = None

json.dump(result, sys.stdout)
'@
    # Encode script as Base64 so stdin stays free for JSON and SSH/sh quoting is exact.
    $scriptBytes = [System.Text.Encoding]::UTF8.GetBytes(($pythonScript -replace "`r`n", "`n"))
    $scriptB64 = [Convert]::ToBase64String($scriptBytes)
    $remoteCmd = "python3 -c `"import base64; exec(base64.b64decode('$scriptB64').decode('utf-8'))`""
    $raw = $requestJson | & ssh $RemoteHost $remoteCmd
    if ($LASTEXITCODE -ne 0) {
        throw "SSH query for installed state on '$RemoteHost' failed."
    }

    $text = ($raw -join "`n").Trim()
    if (-not $text) {
        throw "Empty response while querying state on '$RemoteHost'."
    }
    $parsed = $text | ConvertFrom-Json -AsHashtable
    if (-not $parsed.ContainsKey("state") -or -not ($parsed["state"] -is [hashtable])) {
        $parsed["state"] = @{ components = @{} }
    }
    if (-not $parsed["state"].ContainsKey("components") -or -not ($parsed["state"]["components"] -is [hashtable])) {
        $parsed["state"]["components"] = @{}
    }
    if (-not $parsed.ContainsKey("hashes") -or -not ($parsed["hashes"] -is [hashtable])) {
        $parsed["hashes"] = @{}
    }
    if (-not $parsed.ContainsKey("units") -or -not ($parsed["units"] -is [hashtable])) {
        $parsed["units"] = @{}
    }
    return $parsed
}

function Format-ShortHash {
    param([string]$Hash)

    if ([string]::IsNullOrEmpty($Hash)) {
        return "none"
    }
    return $Hash.Substring(0, [Math]::Min(12, $Hash.Length))
}

function Test-ComponentIsCurrent {
    param(
        [Parameter(Mandatory)][string]$LocalHash,
        [string]$RemoteDiskHash,
        [string]$RemoteStateHash,
        [bool]$UnitInstalled,
        [bool]$UnitActive,
        [bool]$ForceDeploy
    )

    if ($ForceDeploy -or -not $UnitInstalled -or $RemoteDiskHash -ne $LocalHash) {
        return $false
    }
    if (-not [string]::IsNullOrEmpty($RemoteStateHash)) {
        return ($RemoteStateHash -eq $LocalHash)
    }
    # Legacy bootstrap before first .deploy-state.json entry: accept if unit is active.
    return $UnitActive
}

# Load manifest
if (-not (Test-Path -LiteralPath $ManifestPath -PathType Leaf)) {
    throw "Deploy manifest not found: $ManifestPath"
}
$Manifest = Get-Content -LiteralPath $ManifestPath -Raw -Encoding UTF8 | ConvertFrom-Json -AsHashtable
if (-not $Manifest.ContainsKey("components") -or -not ($Manifest["components"] -is [hashtable]) -or $Manifest["components"].Count -eq 0) {
    throw "Deploy manifest does not contain a valid 'components' definition."
}

$AllComponentNames = @($Manifest["components"].Keys | Sort-Object)
$SelectedComponents = if ($Component -and $Component.Count -gt 0) {
    foreach ($name in $Component) {
        if (-not $Manifest["components"].ContainsKey($name)) {
            throw "Unknown component '$name'. Available: $($AllComponentNames -join ', ')"
        }
    }
    @($Component | Select-Object -Unique)
} else {
    $AllComponentNames
}

# Verify we are inside a Git repository
$GitRoot = git rev-parse --show-toplevel 2>$null
if ($LASTEXITCODE -ne 0 -or -not $GitRoot) {
    throw "No Git repository found."
}

$GitRoot = $GitRoot.Trim()
$SourceRevision = (git -C $GitRoot rev-parse HEAD 2>$null).Trim()
if ($LASTEXITCODE -ne 0 -or $SourceRevision -notmatch '^[0-9a-f]{40}$') {
    throw "Could not determine Git source revision."
}

$TrackedChanges = @(git -C $GitRoot status --porcelain --untracked-files=no)
if ($LASTEXITCODE -ne 0) {
    throw "Could not determine Git working tree status."
}
if ($TrackedChanges.Count -gt 0) {
    if ($DryRun) {
        Write-Warning "Tracked changes present (allowed in DryRun)."
    } else {
        throw "Tracked changes prevent an unambiguous deployment revision."
    }
}

# Collect all relevant files (tracked + untracked per .gitignore)
$Files = @(
    git -C $GitRoot `
        -c core.quotepath=false `
        ls-files `
        --cached `
        --others `
        --exclude-standard
)
if ($LASTEXITCODE -ne 0) {
    throw "git ls-files failed."
}

# Also include gitignored explicit config paths from the manifest (e.g. config/*.toml)
# when present locally.
$ExtraManifestFiles = [System.Collections.Generic.List[string]]::new()
foreach ($compName in $AllComponentNames) {
    foreach ($pattern in @($Manifest["components"][$compName]["paths"])) {
        $normalizedPattern = ([string]$pattern) -replace '\\', '/'
        if ($normalizedPattern -match '[\*\?\[]') {
            continue
        }
        $candidatePath = Join-Path $GitRoot $normalizedPattern
        if (Test-Path -LiteralPath $candidatePath -PathType Leaf) {
            $ExtraManifestFiles.Add($normalizedPattern)
        }
    }
}
$Files = Sort-OrdinalUnique -Items (@($Files) + $ExtraManifestFiles.ToArray())

$DotEnvMap = Read-DotEnvMap -Path (Join-Path $GitRoot ".env")
$Pi = Resolve-DeploySetting `
    -ExplicitValue $Pi `
    -EnvKey "DEPLOY_REMOTE_HOST" `
    -DotEnvMap $DotEnvMap `
    -MissingMessage "No SSH target configured. Set DEPLOY_REMOTE_HOST in .env or pass -Pi."
$Target = Resolve-DeploySetting `
    -ExplicitValue $Target `
    -EnvKey "DEPLOY_REMOTE_TARGET" `
    -DotEnvMap $DotEnvMap `
    -MissingMessage "No remote target directory configured. Set DEPLOY_REMOTE_TARGET in .env or pass -Target."

$LocalEnvMap = if ($SkipEnv) { @{} } else { $DotEnvMap }
$LocalSnapshots = @{}
foreach ($name in $SelectedComponents) {
    $definition = $Manifest["components"][$name]
    $patterns = @($definition["paths"])
    $unitName = Get-ComponentUnitName -Definition $definition
    $envKeys = if ($definition.ContainsKey("envKeys") -and $null -ne $definition["envKeys"]) {
        @($definition["envKeys"])
    } else {
        @()
    }
    $LocalSnapshots[$name] = Get-ComponentSnapshot `
        -GitRoot $GitRoot `
        -RepoFiles $Files `
        -Patterns $patterns `
        -UnitName $unitName `
        -EnvKeys $envKeys `
        -EnvMap $LocalEnvMap `
        -IncludeEnv:(-not $SkipEnv)
}

Write-Host "Git repository: $GitRoot"
Write-Host "Revision:       $SourceRevision"
Write-Host "Target:         ${Pi}:${Target}"
Write-Host "Manifest:       $ManifestPath"

$RemoteInfo = Read-RemoteComponentInfo `
    -RemoteHost $Pi `
    -RemoteTarget $Target `
    -StateFileName $RemoteStateFileName `
    -LocalSnapshots $LocalSnapshots

$RemoteState = $RemoteInfo["state"]
$RemoteHashes = $RemoteInfo["hashes"]
$RemoteUnits = $RemoteInfo["units"]
$RemoteRevision = if ($RemoteInfo.ContainsKey("sourceRevision") -and $RemoteInfo["sourceRevision"]) {
    [string]$RemoteInfo["sourceRevision"]
} else {
    "unknown"
}
Write-Host "Pi revision:    $RemoteRevision"
Write-Host ""

$PendingComponents = [System.Collections.Generic.List[string]]::new()

foreach ($name in $SelectedComponents) {
    $localHash = [string]$LocalSnapshots[$name]["hash"]
    $remoteDiskHash = if ($RemoteHashes.ContainsKey($name) -and $null -ne $RemoteHashes[$name]) {
        [string]$RemoteHashes[$name]
    } else {
        $null
    }
    $remoteStateEntry = if ($RemoteState["components"].ContainsKey($name) -and $RemoteState["components"][$name] -is [hashtable]) {
        $RemoteState["components"][$name]
    } else {
        $null
    }
    $remoteStateHash = if ($null -ne $remoteStateEntry -and $remoteStateEntry.ContainsKey("hash") -and $remoteStateEntry["hash"]) {
        [string]$remoteStateEntry["hash"]
    } else {
        $null
    }
    $unitInfo = if ($RemoteUnits.ContainsKey($name) -and $RemoteUnits[$name] -is [hashtable]) {
        $RemoteUnits[$name]
    } else {
        @{ installed = $false; active = $false }
    }
    $unitInstalled = [bool]$unitInfo["installed"]
    $unitActive = [bool]$unitInfo["active"]

    $localShort = Format-ShortHash -Hash $localHash
    $remoteShort = Format-ShortHash -Hash $remoteDiskHash

    $isCurrent = Test-ComponentIsCurrent `
        -LocalHash $localHash `
        -RemoteDiskHash $remoteDiskHash `
        -RemoteStateHash $remoteStateHash `
        -UnitInstalled $unitInstalled `
        -UnitActive $unitActive `
        -ForceDeploy ([bool]$Force)

    if (-not $isCurrent) {
        $status = if ($Force) {
            "forced"
        } elseif ($null -eq $remoteDiskHash) {
            "new"
        } elseif ($remoteDiskHash -ne $localHash) {
            "changed"
        } elseif (-not $unitInstalled) {
            "not installed"
        } else {
            "restart pending"
        }
        Write-Host "[$name] $status (local $localShort, pi $remoteShort)"
        $PendingComponents.Add($name)
    } else {
        Write-Host "[$name] up to date (hash $localShort)"
    }
}

Write-Host ""

if ($PendingComponents.Count -eq 0) {
    Write-Host "Everything up to date; no deployment required."
    exit 0
}

if ($DryRun) {
    Write-Host "DryRun active; no files transferred and no services restarted."
    exit 0
}

# When the target directory already exists, stage only files for pending components
# so a partial deploy (-Component) never overwrites unrelated components on the Pi.
$FilesToStage = if (-not [bool]$RemoteInfo["targetExists"]) {
    Sort-OrdinalUnique -Items $Files
} else {
    $pendingPaths = [System.Collections.Generic.List[string]]::new()
    foreach ($name in $PendingComponents) {
        foreach ($p in $LocalSnapshots[$name]["paths"]) {
            $pendingPaths.Add([string]$p)
        }
    }
    if ($pendingPaths -contains "pyproject.toml" -and ($Files -contains "README.md")) {
        $pendingPaths.Add("README.md")
    }
    Sort-OrdinalUnique -Items $pendingPaths.ToArray()
}

# Temporary deployment staging directory
$TempDir = Join-Path ([System.IO.Path]::GetTempPath()) `
    ("pi-deploy-" + [guid]::NewGuid().ToString("N"))

try {
    New-Item -ItemType Directory -Path $TempDir -Force | Out-Null

    Write-Host "Preparing $($FilesToStage.Count) files..."
    foreach ($RelativePath in $FilesToStage) {
        if ([string]::IsNullOrWhiteSpace($RelativePath)) {
            continue
        }

        $Source = Join-Path $GitRoot $RelativePath
        $Destination = Join-Path $TempDir $RelativePath
        $DestinationDirectory = Split-Path $Destination -Parent
        if (-not (Test-Path -LiteralPath $DestinationDirectory)) {
            New-Item -ItemType Directory -Path $DestinationDirectory -Force | Out-Null
        }
        Copy-Item -LiteralPath $Source -Destination $Destination -Force
    }

    $Utf8NoBom = [System.Text.UTF8Encoding]::new($false)
    if ($SelectedComponents.Count -eq $AllComponentNames.Count) {
        [System.IO.File]::WriteAllText(
            (Join-Path $TempDir ".source-revision"),
            $SourceRevision,
            $Utf8NoBom
        )
    }

    Write-Host "Creating target directory on Pi..."
    & ssh $Pi "mkdir -p '$Target'"
    if ($LASTEXITCODE -ne 0) {
        throw "SSH connection or mkdir on the Pi failed."
    }

    Write-Host "Transferring files..."
    & scp -r "$TempDir/." "${Pi}:${Target}/"
    if ($LASTEXITCODE -ne 0) {
        throw "SCP transfer failed."
    }

    if (-not $SkipEnv) {
        $LocalEnv = Join-Path $GitRoot ".env"
        if (-not (Test-Path -LiteralPath $LocalEnv -PathType Leaf)) {
            throw ".env file not found in repository. Pass -SkipEnv to skip transferring it."
        }
        Write-Host "Transferring .env configuration..."
        Push-Location $GitRoot
        try {
            & scp ".env" "${Pi}:${Target}/.env"
            if ($LASTEXITCODE -ne 0) {
                throw "SCP transfer of .env failed."
            }
            & ssh $Pi "chmod 600 '$Target/.env'"
            if ($LASTEXITCODE -ne 0) {
                throw "Could not set permissions on remote .env."
            }
        }
        finally {
            Pop-Location
        }
    }

    # Update package metadata in remote .venv when pyproject.toml changed.
    $LocalPyprojectHash = Get-FileSha256Hex -Path (Join-Path $GitRoot "pyproject.toml")
    if (($FilesToStage -contains "pyproject.toml") -and [bool]$RemoteInfo["venvExists"] -and ($RemoteInfo["pyprojectHash"] -ne $LocalPyprojectHash)) {
        Write-Host "pyproject.toml changed; updating package in remote .venv..."
        $pipCmd = "cd '$Target' && if .venv/bin/python -m pip show telegram-voice-forwarder >/dev/null 2>&1; then .venv/bin/python -m pip uninstall -y telegram-voice-forwarder >/dev/null; fi && .venv/bin/python -m pip install --disable-pip-version-check -e ."
        & ssh $Pi $pipCmd
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to update pyproject.toml in remote .venv."
        }
    }

    $DeployedAt = [DateTimeOffset]::UtcNow.ToString("o")
    $MissingServices = [System.Collections.Generic.List[string]]::new()

    foreach ($name in $PendingComponents) {
        $definition = $Manifest["components"][$name]
        $restartUnit = Get-ComponentUnitName -Definition $definition
        $unitLabel = if ($definition.ContainsKey("timer") -and $definition["timer"]) { "Timer" } else { "Service" }
        $installScript = [string]$definition["installScript"]
        $updateScript = if ($definition.ContainsKey("updateScript") -and $definition["updateScript"]) {
            [string]$definition["updateScript"]
        } else {
            $null
        }
        $unitInstalled = [bool]$RemoteUnits[$name]["installed"]

        if (-not $unitInstalled) {
            Write-Warning "[$name] $unitLabel '$restartUnit' is not installed on the Pi yet."
            Write-Warning "  Files were transferred; run once on the Pi:"
            Write-Warning "  cd '$Target' && bash '$installScript'"
            $MissingServices.Add($name)
            continue
        }

        if ($updateScript) {
            Write-Host "Updating and restarting $unitLabel '$restartUnit' ($name)..."
            & ssh $Pi "cd '$Target' && bash $updateScript"
        } else {
            Write-Host "Restarting $unitLabel '$restartUnit' ($name)..."
            & ssh $Pi "sudo systemctl restart '$restartUnit'"
        }
        if ($LASTEXITCODE -ne 0) {
            throw "Could not restart $unitLabel '$restartUnit' ($name)."
        }

        # Record the combined hash as fully deployed only when .env was also compared and transferred.
        if (-not $SkipEnv) {
            $RemoteState["components"][$name] = [ordered]@{
                hash           = $LocalSnapshots[$name]["hash"]
                sourceRevision = $SourceRevision
                deployedAt     = $DeployedAt
            }
        }
    }

    if ($SelectedComponents.Count -eq $AllComponentNames.Count) {
        $RemoteState["sourceRevision"] = $SourceRevision
    }
    $RemoteState["updatedAt"] = $DeployedAt
    $StateLocalPath = Join-Path $TempDir $RemoteStateFileName
    $StateJson = ($RemoteState | ConvertTo-Json -Depth 6) + "`n"
    [System.IO.File]::WriteAllText($StateLocalPath, $StateJson, $Utf8NoBom)

    & scp $StateLocalPath "${Pi}:${Target}/${RemoteStateFileName}.tmp"
    if ($LASTEXITCODE -ne 0) {
        throw "SCP transfer of $RemoteStateFileName failed."
    }
    & ssh $Pi "chmod 600 '${Target}/${RemoteStateFileName}.tmp' && mv '${Target}/${RemoteStateFileName}.tmp' '${Target}/${RemoteStateFileName}'"
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to update $RemoteStateFileName on the Pi."
    }

    Write-Host ""
    if ($MissingServices.Count -gt 0) {
        Write-Host "Deployment finished; remaining services to install on the Pi: $($MissingServices -join ', ')"
    } else {
        Write-Host "Deployment completed successfully."
    }
}
finally {
    if (Test-Path -LiteralPath $TempDir) {
        Remove-Item -LiteralPath $TempDir -Recurse -Force
    }
}
