param(
    [Parameter(Mandatory)][string]$JdkHome,
    [Parameter(Mandatory)][string]$IdeaHome
)
$ErrorActionPreference = 'Stop'
$classes = Join-Path $PSScriptRoot 'classes'
New-Item -ItemType Directory -Path $classes -Force | Out-Null
$source = @(Get-ChildItem (Join-Path $PSScriptRoot 'src/codex/batchreview') -Filter '*.java' | ForEach-Object FullName)
& (Join-Path $JdkHome 'bin/javac.exe') --release 21 -encoding UTF-8 -classpath (Join-Path $IdeaHome 'lib/*') -d $classes @source
if ($LASTEXITCODE -ne 0) { throw 'Compilation failed.' }
$package = Join-Path $PSScriptRoot 'codex-batch-inline-review'
$lib = Join-Path $package 'lib'
New-Item -ItemType Directory -Path $lib -Force | Out-Null
& (Join-Path $JdkHome 'bin/jar.exe') --create --file (Join-Path $lib 'codex-batch-inline-review.jar') -C $classes . -C (Join-Path $PSScriptRoot 'resources') .
if ($LASTEXITCODE -ne 0) { throw 'Packaging failed.' }
Compress-Archive -LiteralPath $package -DestinationPath (Join-Path $PSScriptRoot 'codex-batch-inline-review-0.4.24.zip') -Force
