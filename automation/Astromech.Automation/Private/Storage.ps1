# Storage.ps1 - the only file that talks to Azure Storage.
#
# Everything above this file uses six small operations:
#   tables: insert a row, read a row, replace a row (only if unchanged),
#           read a partition
#   blobs : create an append blob if missing, read it, append at a position
#
# Two back ends sit behind those operations:
#   'Rest'   - real Azure Storage (or Azurite) over its REST API.
#   'Memory' - plain hashtables, for fast tests with no emulator.
#
# Why REST and not the Az modules: Az.Storage has no cmdlets for table rows,
# and REST keeps the module free of dependencies in the Automation sandbox.
#
# The two conditions that make the whole safety layer work live here:
#   * Insert fails with 409 if the row exists  -> "first writer wins".
#   * Replace with If-Match fails with 412 if someone else changed the row
#     -> compare-and-swap for the lease and the ledger.

# One HTTP client for the life of the module (it is safe to share).
$script:AstroHttp = [System.Net.Http.HttpClient]::new()
$script:AstroHttp.Timeout = [timespan]::FromSeconds(100)

function New-AstroRequestLimit {
    # When to give up on a request: a context may ask for less than the client's
    # own limit with RequestDeadline, a UTC time that all its requests share (see
    # Watch-AstroLease). Dispose of it after.
    param($Context)
    $limit = [System.Threading.CancellationTokenSource]::new()
    if ($Context.RequestDeadline) {
        $left = $Context.RequestDeadline - [datetime]::UtcNow
        if ($left -gt [timespan]::Zero) { $limit.CancelAfter($left) } else { $limit.Cancel() }
    }
    return $limit
}

# --------------------------------------------------------------------------- #
# Signing in
# --------------------------------------------------------------------------- #

function Get-AstroBearerToken {
    # Get a token from the Automation managed identity: for storage by
    # default, or for another Azure service when -Resource names it.
    # Why the raw identity endpoint and not Get-AzAccessToken: the endpoint
    # only exists inside Azure (Automation, a Hybrid Worker's VM). On a laptop
    # it is absent, so this can never pick up a person's own Azure sign-in by
    # accident.
    param($Context, [string]$Resource = 'https://storage.azure.com/')
    # One cached token per service: a storage token is no use to Azure
    # Resource Manager, and the other way round.
    if ($Resource -eq 'https://storage.azure.com/') { $cache = $Context.Token }
    else {
        if (-not $Context.OtherTokens) { $Context.OtherTokens = @{} }
        if (-not $Context.OtherTokens[$Resource]) { $Context.OtherTokens[$Resource] = @{ Value = $null; Expires = [datetime]::MinValue } }
        $cache = $Context.OtherTokens[$Resource]
    }
    if ($cache.Value -and $cache.Expires -gt [datetime]::UtcNow.AddMinutes(5)) { return $cache.Value }
    $endpoint = $env:IDENTITY_ENDPOINT
    $header = $env:IDENTITY_HEADER
    if (-not $endpoint -or -not $header) {
        throw (New-AstroException 'Auth' ('no managed identity here (IDENTITY_ENDPOINT is not set). ' +
            'Inside Azure Automation it is set for you. For local work use an emulator: New-AstroContext -UseDevelopmentStorage'))
    }
    $url = "$endpoint$(if ($endpoint.Contains('?')) { '&' } else { '?' })resource=$([uri]::EscapeDataString($Resource))&api-version=2019-08-01"
    if ($Context.ClientId) { $url += "&client_id=$([uri]::EscapeDataString($Context.ClientId))" }
    $request = [System.Net.Http.HttpRequestMessage]::new([System.Net.Http.HttpMethod]::Get, $url)
    [void]$request.Headers.TryAddWithoutValidation('X-IDENTITY-HEADER', $header)
    [void]$request.Headers.TryAddWithoutValidation('Metadata', 'true')
    $limit = New-AstroRequestLimit $Context
    try {
        $response = $script:AstroHttp.Send($request, $limit.Token)
        $text = $response.Content.ReadAsStringAsync($limit.Token).GetAwaiter().GetResult()
    } finally { $limit.Dispose() }
    if (-not $response.IsSuccessStatusCode) {
        throw (New-AstroException 'Auth' "managed identity sign-in failed (HTTP $([int]$response.StatusCode)): $text")
    }
    $body = ConvertFrom-AstroJson $text
    $cache.Value = [string]$body['access_token']
    $cache.Expires = [System.DateTimeOffset]::FromUnixTimeSeconds([long]$body['expires_on']).UtcDateTime
    return $cache.Value
}

function Get-AstroTokenIdentity {
    # Who an Entra ID access token was issued to, as "oid <object id>, app
    # <app id>", read from its claims; $null if it is not a JWT with them.
    # Only the claims are read, not the signature: the token came straight
    # from the managed identity endpoint, and Storage checks the signature
    # on every request it is used for.
    param([string]$Token)
    $parts = $Token.Split('.')
    if ($parts.Count -ne 3) { return $null }
    $body = $parts[1].Replace('-', '+').Replace('_', '/')
    $body += '=' * ((4 - $body.Length % 4) % 4)
    try { $claims = ConvertFrom-AstroJson ([System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($body))) }
    catch { return $null }
    if ($claims -isnot [System.Collections.IDictionary]) { return $null }
    $app = if ($claims['appid']) { $claims['appid'] } else { $claims['azp'] }
    $found = @()
    if ($claims['oid'] -is [string] -and $claims['oid']) { $found += "oid $($claims['oid'])" }
    if ($app -is [string] -and $app) { $found += "app $app" }
    if (-not $found) { return $null }
    return $found -join ', '
}

function Get-AstroWorkloadIdentity {
    # The name the audit trail records for this run's identity. With a
    # managed identity it is the identity Entra ID signed in, read from the
    # storage token, after the -WorkloadIdentity label: for example
    # "automation-managed-identity (oid 1b2c..., app 9f8e...)". A label alone
    # is only a claim, so if the token can't be read the name says so. The
    # in-memory store and an emulator have no token: their label is used.
    param($Context)
    if ($Context.VerifiedIdentity) { return $Context.VerifiedIdentity }
    $label = [string]$Context.WorkloadIdentity
    if ($Context.Kind -eq 'Memory' -or $Context.Auth -ne 'ManagedIdentity') { return $label }
    try {
        $who = Get-AstroTokenIdentity (Get-AstroBearerToken $Context)
        $reason = 'not verified: the token names no identity'
    } catch {
        $who = $null
        $reason = 'not verified: no token'
    }
    $name = if ($who) { "$label ($who)" } else { "$label ($reason)" }
    # Cache only a verified name; an unverified one is tried again next time.
    if ($who) { $Context.VerifiedIdentity = $name }
    return $name
}

# The only hosts a saved operation URL may point at: Azure Resource Manager,
# in the public cloud and the two sovereign clouds. The GET carries the
# managed identity's token, so it must never be sent anywhere else, whatever
# a ledger row says.
$script:AstroArmHosts = @('management.azure.com', 'management.usgovcloudapi.net', 'management.chinacloudapi.cn')

function Read-AstroOperation {
    # Ask Azure about a saved operation URL: one GET. Returns
    # @{ StatusCode; Content }. It only reads; it changes nothing in Azure.
    #
    # Tests (and anyone with their own way to reach Azure) put a script block
    # in the context's OperationReader: it is given the URL and returns the
    # same shape. Without one, the GET is signed with the managed identity.
    param($Context, [string]$Url)
    if ($Context.OperationReader) {
        $answer = & $Context.OperationReader $Url
        return @{ StatusCode = [int]$answer.StatusCode; Content = [string]$answer.Content }
    }
    try { return Send-AstroArmRequest $Context 'GET' $Url }
    catch {
        # Keep the wording the rest of the module (and its tests) expect for
        # a URL that is not Resource Manager's.
        if ((Get-AstroErrorKind $_) -eq 'NotArm') { throw "the saved operation URL is $($_.Exception.Message); it was not asked" }
        throw
    }
}

function Send-AstroArmRequest {
    # Send one request to Azure Resource Manager, signed with the managed
    # identity. Returns @{ StatusCode; Content }. Like Send-AstroRequest it
    # never throws on an HTTP status: the caller decides what 404 or 409 means.
    #
    # Used by New-AstroRunbookStage to create and read Automation jobs.
    #
    # Tests put a script block in the context's ArmClient: it is given the
    # method, the URL and the JSON body (or $null) and returns the same shape.
    param($Context, [ValidateSet('GET', 'PUT')][string]$Method, [string]$Url, [string]$Body)
    if ($Context.ArmClient) {
        $answer = & $Context.ArmClient $Method $Url $Body
        return @{ StatusCode = [int]$answer.StatusCode; Content = [string]$answer.Content }
    }
    # The request carries the managed identity's token, so it may only ever go
    # to Resource Manager itself, whatever a ledger row or a stage says.
    $uri = [uri]$Url
    if ($uri.Scheme -ne 'https' -or $uri.Host -notin $script:AstroArmHosts) {
        throw (New-AstroException 'NotArm' "not an Azure Resource Manager address ($($uri.Host))")
    }
    # A token for Resource Manager itself (same cloud as the URL).
    $token = Get-AstroBearerToken $Context -Resource "https://$($uri.Host)/"
    $request = [System.Net.Http.HttpRequestMessage]::new([System.Net.Http.HttpMethod]::new($Method), $uri)
    [void]$request.Headers.TryAddWithoutValidation('Authorization', "Bearer $token")
    if ($null -ne $Body -and $Method -eq 'PUT') {
        $request.Content = [System.Net.Http.StringContent]::new($Body, [System.Text.Encoding]::UTF8, 'application/json')
    }
    $response = $script:AstroHttp.Send($request)
    return @{
        StatusCode = [int]$response.StatusCode
        Content    = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
    }
}

function Get-AstroHmac {
    # HMAC-SHA256 signature used by the emulator's shared key.
    param([string]$Key, [string]$Text)
    $hmac = [System.Security.Cryptography.HMACSHA256]::new([System.Convert]::FromBase64String($Key))
    try { return [System.Convert]::ToBase64String($hmac.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($Text))) }
    finally { $hmac.Dispose() }
}

function Send-AstroRequest {
    # Send one request to the Table or Blob service and hand back the status,
    # headers and body. It never throws on an HTTP status: the caller decides
    # what 404, 409 and 412 mean.
    param(
        $Context,
        [ValidateSet('Table', 'Blob')][string]$Service,
        [string]$Method,
        [string]$Path,            # already URL-encoded, no leading slash
        [string]$Query = '',      # already URL-encoded, no leading "?"
        [hashtable]$Headers = @{},
        [byte[]]$Body,
        [string]$ContentType
    )
    $endpoint = if ($Service -eq 'Table') { $Context.TableEndpoint } else { $Context.BlobEndpoint }
    $url = "$($endpoint.TrimEnd('/'))/$Path"
    if ($Query) { $url += "?$Query" }
    $uri = [uri]$url
    $request = [System.Net.Http.HttpRequestMessage]::new([System.Net.Http.HttpMethod]::new($Method), $uri)

    # Headers every storage request carries.
    $all = @{} + $Headers
    $all['x-ms-date'] = [datetime]::UtcNow.ToString('R', [cultureinfo]::InvariantCulture)
    $all['x-ms-version'] = if ($Service -eq 'Table') { '2019-02-02' } else { '2021-08-06' }
    if ($Service -eq 'Table') {
        $all['Accept'] = 'application/json;odata=minimalmetadata'
        $all['DataServiceVersion'] = '3.0;NetFx'
        $all['MaxDataServiceVersion'] = '3.0;NetFx'
    }

    # A body, or an explicit empty one so PUT and POST send Content-Length: 0.
    $length = 0
    if ($null -ne $Body -and $Body.Length -gt 0) {
        $request.Content = [System.Net.Http.ByteArrayContent]::new($Body)
        $length = $Body.Length
    } elseif ($Method -in 'PUT', 'POST') {
        $request.Content = [System.Net.Http.ByteArrayContent]::new([byte[]]::new(0))
    }
    if ($ContentType -and $request.Content) {
        [void]$request.Content.Headers.TryAddWithoutValidation('Content-Type', $ContentType)
    }

    if ($Context.Auth -eq 'ManagedIdentity') {
        $all['Authorization'] = "Bearer $(Get-AstroBearerToken $Context)"
    } else {
        # Emulator only: sign with the account key.
        $account = $Context.AccountName
        if ($Service -eq 'Table') {
            # Table "SharedKeyLite": the date, then the resource path.
            $resource = "/$account$($uri.AbsolutePath)"
            $signature = Get-AstroHmac $Context.AccountKey "$($all['x-ms-date'])`n$resource"
            $all['Authorization'] = "SharedKeyLite ${account}:$signature"
        } else {
            # Blob "SharedKey": verb, standard headers, x-ms-* headers, then
            # the resource path with its query parameters.
            $ms = [string[]]@($all.Keys | Where-Object { $_ -like 'x-ms-*' } | ForEach-Object { $_.ToLowerInvariant() })
            [array]::Sort($ms, [System.StringComparer]::Ordinal)
            $canonHeaders = ($ms | ForEach-Object { "${_}:$($all[$_])`n" }) -join ''
            $resource = "/$account$($uri.AbsolutePath)"
            if ($Query) {
                $pairs = $Query.Split('&') | ForEach-Object {
                    $name, $value = $_.Split('=', 2)
                    [pscustomobject]@{ Name = $name.ToLowerInvariant(); Value = [uri]::UnescapeDataString([string]$value) }
                } | Sort-Object Name
                foreach ($p in $pairs) { $resource += "`n$($p.Name):$($p.Value)" }
            }
            $toSign = @(
                $Method, '', '', $(if ($length -gt 0) { "$length" } else { '' }), '', [string]$ContentType, '', '',
                [string]$all['If-Match'], [string]$all['If-None-Match'], '', ''
            ) -join "`n"
            $toSign += "`n$canonHeaders$resource"
            $all['Authorization'] = "SharedKey ${account}:$(Get-AstroHmac $Context.AccountKey $toSign)"
        }
    }
    foreach ($name in $all.Keys) { [void]$request.Headers.TryAddWithoutValidation($name, [string]$all[$name]) }

    $limit = New-AstroRequestLimit $Context
    $response = $null
    try {
        $response = $script:AstroHttp.Send($request, $limit.Token)
        $bytes = $response.Content.ReadAsByteArrayAsync($limit.Token).GetAwaiter().GetResult()
        $responseHeaders = @{}
        foreach ($h in $response.Headers) { $responseHeaders[$h.Key] = ($h.Value -join ',') }
        return @{ Status = [int]$response.StatusCode; Headers = $responseHeaders; Bytes = $bytes }
    } finally {
        if ($response) { $response.Dispose() }
        $limit.Dispose()
    }
}

function Get-AstroResponseError {
    # A short, readable error for an unexpected HTTP status.
    param([string]$What, $Response)
    $text = [System.Text.Encoding]::UTF8.GetString($Response.Bytes)
    if ($text.Length -gt 300) { $text = $text.Substring(0, 300) }
    return New-AstroException 'Storage' "$What failed (HTTP $($Response.Status)): $text"
}

# --------------------------------------------------------------------------- #
# Tables
# --------------------------------------------------------------------------- #

function ConvertTo-AstroTableBody {
    # A row as the JSON the Table service wants. Dates need a type note
    # ("name@odata.type": "Edm.DateTime"); whole numbers go as plain numbers,
    # which the service stores as 32-bit integers - the same as the Python SDK
    # writes, so Python can read the row back as an int.
    param([hashtable]$Entity)
    $out = @{}
    foreach ($name in $Entity.Keys) {
        $value = $Entity[$name]
        if ($null -eq $value) { continue }   # Table storage has no nulls: leave it out
        if ($value -is [datetime]) {
            $out[$name] = $value.ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss.fffffff'Z'", [cultureinfo]::InvariantCulture)
            $out["$name@odata.type"] = 'Edm.DateTime'
        } else {
            $out[$name] = $value
        }
    }
    return [System.Text.Encoding]::UTF8.GetBytes((ConvertTo-AstroJson $out -Compact -Unicode))
}

function ConvertFrom-AstroTableRow {
    # A row from the service's JSON back to plain values (dates as UTC
    # DateTime, whole numbers as int).
    param([hashtable]$Raw)
    $entity = @{}
    foreach ($name in $Raw.Keys) {
        if ($name.Contains('@odata.type') -or $name.StartsWith('odata.')) { continue }
        $value = $Raw[$name]
        $type = $Raw["$name@odata.type"]
        if ($type -eq 'Edm.DateTime') {
            $value = [System.DateTimeOffset]::Parse([string]$value, [cultureinfo]::InvariantCulture).UtcDateTime
        } elseif ($type -eq 'Edm.Int64') {
            $value = [long]$value
        } elseif ($value -is [long] -and $value -ge [int]::MinValue -and $value -le [int]::MaxValue) {
            $value = [int]$value
        }
        $entity[$name] = $value
    }
    return $entity
}

function Get-AstroEntityPath {
    # The URL path of one row: table(PartitionKey='..',RowKey='..').
    param([string]$Table, [string]$PartitionKey, [string]$RowKey)
    $pk = [uri]::EscapeDataString($PartitionKey.Replace("'", "''"))
    $rk = [uri]::EscapeDataString($RowKey.Replace("'", "''"))
    return "$Table(PartitionKey='$pk',RowKey='$rk')"
}

function Copy-AstroEntity {
    # A shallow copy, so the in-memory store never shares a row with a caller.
    param([hashtable]$Entity)
    $copy = @{}
    foreach ($name in $Entity.Keys) { if ($null -ne $Entity[$name]) { $copy[$name] = $Entity[$name] } }
    return $copy
}

function Add-AstroEntity {
    # Insert a row. Returns $false (and changes nothing) if it already exists.
    param($Context, [string]$Table, [hashtable]$Entity)
    if ($Context.Kind -eq 'Memory') {
        $mem = $Context.Memory
        [System.Threading.Monitor]::Enter($mem.SyncRoot)
        try {
            if (-not $mem.Tables.ContainsKey($Table)) { throw (New-AstroException 'Storage' "table $Table does not exist") }
            $key = "$($Entity.PartitionKey)`n$($Entity.RowKey)"
            if ($mem.Tables[$Table].ContainsKey($key)) { return $false }
            $mem.ETag++
            $mem.Tables[$Table][$key] = @{ Entity = (Copy-AstroEntity $Entity); ETag = "m$($mem.ETag)" }
            return $true
        } finally { [System.Threading.Monitor]::Exit($mem.SyncRoot) }
    }
    $response = Send-AstroRequest $Context Table POST $Table -Headers @{ Prefer = 'return-no-content' } `
        -Body (ConvertTo-AstroTableBody $Entity) -ContentType 'application/json'
    if ($response.Status -eq 409) { return $false }
    if ($response.Status -notin 201, 204) { throw (Get-AstroResponseError "insert into table $Table" $response) }
    return $true
}

function Get-AstroEntity {
    # Read one row. Returns @{ Entity; ETag } or $null if there is no such row.
    param($Context, [string]$Table, [string]$PartitionKey, [string]$RowKey)
    if ($Context.Kind -eq 'Memory') {
        $mem = $Context.Memory
        [System.Threading.Monitor]::Enter($mem.SyncRoot)
        try {
            if (-not $mem.Tables.ContainsKey($Table)) { return $null }
            $row = $mem.Tables[$Table]["$PartitionKey`n$RowKey"]
            if ($null -eq $row) { return $null }
            return @{ Entity = (Copy-AstroEntity $row.Entity); ETag = $row.ETag }
        } finally { [System.Threading.Monitor]::Exit($mem.SyncRoot) }
    }
    $response = Send-AstroRequest $Context Table GET (Get-AstroEntityPath $Table $PartitionKey $RowKey)
    if ($response.Status -eq 404) { return $null }
    if ($response.Status -ne 200) { throw (Get-AstroResponseError "read from table $Table" $response) }
    $raw = ConvertFrom-AstroJson ([System.Text.Encoding]::UTF8.GetString($response.Bytes))
    return @{ Entity = (ConvertFrom-AstroTableRow $raw); ETag = [string]$response.Headers['ETag'] }
}

function Set-AstroEntity {
    # Replace a row, but only if it still has the ETag we read. Returns $false
    # if someone changed (or removed) it in between. This is the
    # compare-and-swap the lease and the ledger are built on.
    param($Context, [string]$Table, [hashtable]$Entity, [string]$ETag)
    if ($Context.Kind -eq 'Memory') {
        $mem = $Context.Memory
        [System.Threading.Monitor]::Enter($mem.SyncRoot)
        try {
            $key = "$($Entity.PartitionKey)`n$($Entity.RowKey)"
            if (-not $mem.Tables.ContainsKey($Table)) { return $false }
            $row = $mem.Tables[$Table][$key]
            if ($null -eq $row -or $row.ETag -ne $ETag) { return $false }
            $mem.ETag++
            $mem.Tables[$Table][$key] = @{ Entity = (Copy-AstroEntity $Entity); ETag = "m$($mem.ETag)" }
            return $true
        } finally { [System.Threading.Monitor]::Exit($mem.SyncRoot) }
    }
    $response = Send-AstroRequest $Context Table PUT (Get-AstroEntityPath $Table $Entity.PartitionKey $Entity.RowKey) `
        -Headers @{ 'If-Match' = $ETag } -Body (ConvertTo-AstroTableBody $Entity) -ContentType 'application/json'
    if ($response.Status -in 412, 404) { return $false }
    if ($response.Status -ne 204) { throw (Get-AstroResponseError "replace in table $Table" $response) }
    return $true
}

function Get-AstroPartition {
    # Every row of one partition. A table that was never made reads as empty
    # (so "no approvals table yet" means "no approvals").
    param($Context, [string]$Table, [string]$PartitionKey)
    $rows = [System.Collections.Generic.List[object]]::new()
    if ($Context.Kind -eq 'Memory') {
        $mem = $Context.Memory
        [System.Threading.Monitor]::Enter($mem.SyncRoot)
        try {
            if ($mem.Tables.ContainsKey($Table)) {
                foreach ($row in $mem.Tables[$Table].Values) {
                    if ($row.Entity.PartitionKey -ceq $PartitionKey) { $rows.Add((Copy-AstroEntity $row.Entity)) }
                }
            }
        } finally { [System.Threading.Monitor]::Exit($mem.SyncRoot) }
        return , $rows.ToArray()
    }
    $filter = [uri]::EscapeDataString("PartitionKey eq '$($PartitionKey.Replace("'", "''"))'")
    $next = ''
    do {
        $response = Send-AstroRequest $Context Table GET "$Table()" -Query "`$filter=$filter$next"
        if ($response.Status -eq 404) { break }
        if ($response.Status -ne 200) { throw (Get-AstroResponseError "query table $Table" $response) }
        $raw = ConvertFrom-AstroJson ([System.Text.Encoding]::UTF8.GetString($response.Bytes))
        foreach ($item in $raw['value']) { $rows.Add((ConvertFrom-AstroTableRow $item)) }
        # The service pages long results: follow the continuation headers.
        $npk = $response.Headers['x-ms-continuation-NextPartitionKey']
        $nrk = $response.Headers['x-ms-continuation-NextRowKey']
        $next = if ($npk) { "&NextPartitionKey=$([uri]::EscapeDataString($npk))" + $(if ($nrk) { "&NextRowKey=$([uri]::EscapeDataString($nrk))" }) } else { '' }
    } while ($next)
    return , $rows.ToArray()
}

function Test-AstroTableWritable {
    # $true if the signed-in identity can add a row to $Table. It tries: it
    # inserts a throwaway row, then deletes it. HTTP 403 means it cannot. A
    # missing table is created first, because an identity that can create the
    # table can also write to it. Any other answer throws: the caller cannot
    # tell, so it must stop. In memory, the tables in Memory.ReadOnlyTables
    # stand for ones this identity may only read.
    param($Context, [string]$Table)
    if ($Context.Kind -eq 'Memory') { return $Table -notin $Context.Memory.ReadOnlyTables }
    # Real approval partitions are encode(runbook_id|run_id), and runbook ids
    # never start with "@", so a probe row is never read as an approval.
    $probe = @{ PartitionKey = '@astromech-write-probe'; RowKey = [guid]::NewGuid().ToString('N') }
    foreach ($attempt in 1, 2) {
        $response = Send-AstroRequest $Context Table POST $Table -Headers @{ Prefer = 'return-no-content' } `
            -Body (ConvertTo-AstroTableBody $probe) -ContentType 'application/json'
        if ($response.Status -in 201, 204) {
            # A leftover probe row is harmless, so a failed delete is ignored.
            try {
                [void](Send-AstroRequest $Context Table DELETE (Get-AstroEntityPath $Table $probe.PartitionKey $probe.RowKey) `
                    -Headers @{ 'If-Match' = '*' })
            } catch { Write-Verbose "probe row left in $Table ($(Get-AstroErrorText $_))" }
            return $true
        }
        if ($response.Status -eq 403) { return $false }
        if ($response.Status -ne 404 -or $attempt -eq 2) { throw (Get-AstroResponseError "test writing to table $Table" $response) }
        $body = [System.Text.Encoding]::UTF8.GetBytes((ConvertTo-AstroJson @{ TableName = $Table } -Compact))
        $created = Send-AstroRequest $Context Table POST 'Tables' -Headers @{ Prefer = 'return-no-content' } `
            -Body $body -ContentType 'application/json'
        if ($created.Status -eq 403) { return $false }
        if ($created.Status -notin 201, 204, 409) { throw (Get-AstroResponseError "create table $Table" $created) }
    }
}

function New-AstroTable {
    # Create a table if it is missing.
    param($Context, [string]$Table)
    if ($Context.Kind -eq 'Memory') {
        $mem = $Context.Memory
        [System.Threading.Monitor]::Enter($mem.SyncRoot)
        try { if (-not $mem.Tables.ContainsKey($Table)) { $mem.Tables[$Table] = @{} } }
        finally { [System.Threading.Monitor]::Exit($mem.SyncRoot) }
        return
    }
    $body = [System.Text.Encoding]::UTF8.GetBytes((ConvertTo-AstroJson @{ TableName = $Table } -Compact))
    $response = Send-AstroRequest $Context Table POST 'Tables' -Headers @{ Prefer = 'return-no-content' } `
        -Body $body -ContentType 'application/json'
    if ($response.Status -notin 201, 204, 409) { throw (Get-AstroResponseError "create table $Table" $response) }
}

# --------------------------------------------------------------------------- #
# Append blobs (the write-once audit store)
# --------------------------------------------------------------------------- #

function Get-AstroBlobPath {
    # container/blob, each path part URL-encoded (the blob name itself holds
    # "%" characters, which must be sent as %25).
    param([string]$Container, [string]$BlobName)
    return "$Container/" + (($BlobName.Split('/') | ForEach-Object { [uri]::EscapeDataString($_) }) -join '/')
}

function New-AstroContainer {
    # Create the audit container if it is missing. (It then has no
    # immutability policy: that is set once, by a person, in Azure.)
    param($Context)
    if ($Context.Kind -eq 'Memory') { $Context.Memory.ContainerExists = $true; return }
    $response = Send-AstroRequest $Context Blob PUT $Context.AuditContainer -Query 'restype=container'
    if ($response.Status -notin 201, 409) { throw (Get-AstroResponseError "create container $($Context.AuditContainer)" $response) }
}

function Test-AstroContainerImmutable {
    # True if the audit container has an immutability policy or a legal hold,
    # which is what makes the audit truly write-once.
    param($Context)
    if ($Context.Kind -eq 'Memory') { return [bool]$Context.Memory.Immutable }
    $response = Send-AstroRequest $Context Blob GET $Context.AuditContainer -Query 'restype=container'
    if ($response.Status -ne 200) { throw (Get-AstroResponseError "read container $($Context.AuditContainer)" $response) }
    return ($response.Headers['x-ms-has-immutability-policy'] -eq 'true') -or ($response.Headers['x-ms-has-legal-hold'] -eq 'true')
}

function Read-AstroBlob {
    # The blob's bytes, or $null if it does not exist.
    param($Context, [string]$BlobName)
    if ($Context.Kind -eq 'Memory') {
        $mem = $Context.Memory
        [System.Threading.Monitor]::Enter($mem.SyncRoot)
        try {
            if (-not $mem.Blobs.ContainsKey($BlobName)) { return $null }
            return , ([byte[]]$mem.Blobs[$BlobName].ToArray())
        } finally { [System.Threading.Monitor]::Exit($mem.SyncRoot) }
    }
    $response = Send-AstroRequest $Context Blob GET (Get-AstroBlobPath $Context.AuditContainer $BlobName)
    if ($response.Status -eq 404) { return $null }
    if ($response.Status -ne 200) { throw (Get-AstroResponseError "read blob $BlobName" $response) }
    return , ([byte[]]$response.Bytes)
}

function New-AstroAppendBlob {
    # Create an empty append blob, leaving an existing one untouched.
    # "If-None-Match: *" matters: without it, create would wipe the trail.
    param($Context, [string]$BlobName)
    if ($Context.Kind -eq 'Memory') {
        $mem = $Context.Memory
        [System.Threading.Monitor]::Enter($mem.SyncRoot)
        try { if (-not $mem.Blobs.ContainsKey($BlobName)) { $mem.Blobs[$BlobName] = [System.Collections.Generic.List[byte]]::new() } }
        finally { [System.Threading.Monitor]::Exit($mem.SyncRoot) }
        return
    }
    $response = Send-AstroRequest $Context Blob PUT (Get-AstroBlobPath $Context.AuditContainer $BlobName) `
        -Headers @{ 'x-ms-blob-type' = 'AppendBlob'; 'If-None-Match' = '*' }
    if ($response.Status -notin 201, 409, 412) { throw (Get-AstroResponseError "create blob $BlobName" $response) }
}

function Add-AstroBlobBlock {
    # Append bytes, but only if the blob is exactly $ExpectedSize bytes long.
    # Returns $false if it is not: another writer appended first, so the
    # caller must re-read and try again. Two writers can never interleave.
    param($Context, [string]$BlobName, [byte[]]$Data, [long]$ExpectedSize)
    if ($Context.Kind -eq 'Memory') {
        $mem = $Context.Memory
        [System.Threading.Monitor]::Enter($mem.SyncRoot)
        try {
            if ($mem.FailAudit) { throw (New-AstroException 'Storage' 'audit store unavailable (test)') }
            if (-not $mem.Blobs.ContainsKey($BlobName)) { throw (New-AstroException 'Storage' "blob $BlobName does not exist") }
            if ($mem.Blobs[$BlobName].Count -ne $ExpectedSize) { return $false }
            $mem.Blobs[$BlobName].AddRange($Data)
            return $true
        } finally { [System.Threading.Monitor]::Exit($mem.SyncRoot) }
    }
    $response = Send-AstroRequest $Context Blob PUT (Get-AstroBlobPath $Context.AuditContainer $BlobName) -Query 'comp=appendblock' `
        -Headers @{ 'x-ms-blob-condition-appendpos' = "$ExpectedSize" } -Body $Data -ContentType 'application/octet-stream'
    if ($response.Status -eq 412) { return $false }
    if ($response.Status -ne 201) { throw (Get-AstroResponseError "append to blob $BlobName" $response) }
    return $true
}
