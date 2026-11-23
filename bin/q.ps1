# Windows equivalent of bin/q. Usage: pwsh bin/q.ps1 <command> [args...]
param([Parameter(ValueFromRemainingArguments=$true)][string[]]$Cmd)
if (-not $Cmd) { Write-Error "usage: q.ps1 command [args...]"; exit 64 }
$log = New-TemporaryFile
try {
  $rest = @($Cmd | Select-Object -Skip 1)
  & $Cmd[0] @rest *> $log.FullName
  $status = if ($null -ne $LASTEXITCODE) { $LASTEXITCODE } elseif ($?) { 0 } else { 1 }
  $lines = @(Get-Content $log.FullName)
  $n = $lines.Count
  if ($status -eq 0) {
    if ($n -gt 30) { "[q] $($n-30) earlier lines omitted; showing last 30 of $n" }
    $lines | Select-Object -Last 30
  } elseif ($n -le 60) { $lines; "[q] command exited $status" }
  else {
    $lines | Select-Object -First 15
    "[q] ... $($n-60) lines omitted ..."
    $lines | Select-Object -Last 45
    "[q] command exited $status (showing 60 of $n lines)"
  }
} finally { Remove-Item $log.FullName -Force -ErrorAction SilentlyContinue }
exit $status
