param([Parameter(Mandatory)][string]$Version,[switch]$Activate)
$ErrorActionPreference='Stop'
$base="$HOME\.t3"
$state=Get-Content "$base\userdata\server-runtime.json" -Raw|ConvertFrom-Json
$old=$state.serverVersion
if(!$state.serviceManaged -or $old -notmatch '^\d+\.\d+\.\d+$' -or $Version -notmatch '^\d+\.\d+\.\d+$' -or ($Activate -and [version]$Version -le [version]$old)){throw 'Invalid release'}
$exe="$base\runtime\versions\$old\t3.exe"
$origin="http://127.0.0.1:$([int]$state.port)"
if($origin -ne $state.origin -or (Get-Process -Id $state.pid).Path -ne $exe -or !(Get-NetTCPConnection -LocalPort $state.port -State Listen|Where-Object OwningProcess -eq $state.pid)){throw 'Not the managed local server'}
$d=Invoke-RestMethod "$origin/.well-known/t3/environment" -NoProxy -MaximumRedirection 0 -TimeoutSec 5
if($d.environmentId -ne (Get-Content "$base\userdata\environment-id" -Raw).Trim() -or $d.orchestrationProtocolVersion -ne 2 -or $d.capabilities.serverSelfUpdate -ne 'boot-service'){throw 'Unexpected environment'}
if(!(Test-Path "$base\runtime\versions\$Version\.jira-digest")){throw 'No private build'}
$session=& $exe auth session issue --base-dir $base --scope environment:maintain --ttl 2m --label 'Local idle upgrade' --json 2>$null|ConvertFrom-Json
if(!$session.token -or !$session.sessionId){throw 'Could not obtain short-lived maintenance session'}
$socket=[Net.WebSockets.ClientWebSocket]::new()
$cancel=[Threading.CancellationTokenSource]::new(105000)
try {
 $socket.Options.Proxy=$null
 $socket.Options.SetRequestHeader('Authorization','Bearer '+$session.token)
 $socket.ConnectAsync("ws://127.0.0.1:$($state.port)/ws?orchestrationProtocol=2",$cancel.Token).GetAwaiter().GetResult()|Out-Null
 if($Activate){
  # Last gate after the socket handshake; do not send a restart if work resumed.
  & 'C:\Python314\python.exe' -E -s -B "$PSScriptRoot\update.py" --guard *> $null
  if($LASTEXITCODE -ne 0){'{"deferred":true}';return}
 }
 $msg=@{_tag='Request';id='1';tag='server.updateServer';payload=@{targetVersion=$Version;stageOnly=(!$Activate)};headers=@()}|ConvertTo-Json -Compress -Depth 5
 $buffer=[ArraySegment[byte]]::new([Text.Encoding]::UTF8.GetBytes($msg))
 $socket.SendAsync($buffer,[Net.WebSockets.WebSocketMessageType]::Text,$true,$cancel.Token).GetAwaiter().GetResult()|Out-Null
 $buf=[byte[]]::new(65536)
 do {
  $response=$socket.ReceiveAsync([ArraySegment[byte]]::new($buf),$cancel.Token).GetAwaiter().GetResult()
  if(!$response.EndOfMessage -or $response.MessageType -eq 'Close'){throw 'Missing RPC acknowledgement'}
  $r=[Text.Encoding]::UTF8.GetString($buf,0,$response.Count)|ConvertFrom-Json
 }while($r._tag -ne 'Exit' -or $r.requestId -ne '1')
 if($r.exit._tag -ne 'Success' -or $r.exit.value.targetVersion -ne $Version -or $r.exit.value.method -ne 'boot-service'){throw "Update refused ($($r.exit._tag))"}
 if($Activate -and !$r.exit.value.updateId){throw 'Missing update ID'}
 $r.exit.value|Select-Object targetVersion,method,updateId|ConvertTo-Json -Compress
} finally {
 $socket.Dispose();$cancel.Dispose()
 if(!$Activate){& $exe auth session revoke $session.sessionId --base-dir $base *> $null}
}
