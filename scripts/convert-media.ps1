<#
.SYNOPSIS
Creates Windows-friendly VTX audio or video proxy files from local media.
.DESCRIPTION
Auto uses the first picture stream when present and otherwise exports audio.
Audio mode extracts the first audio stream even when the source is a video.
Outputs are 48 kHz PCM WAV or up to 1080p H.264/AAC MP4. Existing files are preserved.
.EXAMPLE
./convert-media.ps1 -Path 'D:\Media\scene.mov' -Mode Video
.EXAMPLE
./convert-media.ps1 -Path 'D:\Media\foley.flac' -Mode Audio -OutputDirectory 'D:\Media\VTX proxies'
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory, Position = 0)]
    [string[]] $Path,

    [ValidateSet('Auto', 'Audio', 'Video')]
    [string] $Mode = 'Auto',

    [string] $OutputDirectory
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

function Find-MediaTool {
    param([string] $Name)

    $command = Get-Command "$Name.exe" -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($command) { return $command.Source }

    # WinGet updates the user's PATH without refreshing PowerShell processes already open.
    $userPath = [string][Environment]::GetEnvironmentVariable('Path', 'User')
    foreach ($entry in ($userPath -split ';')) {
        $directory = [Environment]::ExpandEnvironmentVariables($entry.Trim().Trim('"'))
        if (-not [System.IO.Path]::IsPathRooted($directory)) { continue }
        $candidate = [System.IO.Path]::Combine($directory, "$Name.exe")
        if ([System.IO.File]::Exists($candidate)) { return $candidate }
    }

    throw 'FFmpeg and ffprobe are required. Install the Gyan.FFmpeg package in WinGet and reopen PowerShell.'
}

$encoder = Find-MediaTool 'ffmpeg'
$probe = Find-MediaTool 'ffprobe'

foreach ($sourcePath in $Path) {
    $source = Get-Item -LiteralPath $sourcePath
    if ($source -isnot [System.IO.FileInfo]) { throw "Select a media file: $sourcePath" }

    $probeOptions = @('-v', 'error', '-show_entries', 'stream=index,codec_type,channels:stream_disposition=attached_pic',
        '-of', 'json', '-i', $source.FullName)
    $probeResult = & $probe @probeOptions
    if ($LASTEXITCODE -ne 0) { throw "Could not inspect $($source.Name) as a media file." }
    $streams = ($probeResult -join [Environment]::NewLine | ConvertFrom-Json).streams
    $picture = $streams | Where-Object { $_.codec_type -eq 'video' -and $_.disposition.attached_pic -ne 1 } |
        Select-Object -First 1
    $sound = $streams | Where-Object codec_type -eq 'audio' | Select-Object -First 1
    $useVideo = $Mode -eq 'Video' -or ($Mode -eq 'Auto' -and $picture)
    if ($useVideo -and -not $picture) { throw "$($source.Name) has no video stream." }
    if (-not $useVideo -and -not $sound) { throw "$($source.Name) has no audio stream." }

    $targetDirectory = $source.DirectoryName
    if ($OutputDirectory) {
        $targetDirectory = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory)
        [System.IO.Directory]::CreateDirectory($targetDirectory) | Out-Null
    }

    $options = @('-hide_banner', '-loglevel', 'error', '-nostdin', '-n', '-i', $source.FullName,
        '-map_metadata', '-1', '-map_chapters', '-1')

    if ($useVideo) {
        $extension = '.mp4'
        $scale = "scale=w='min(1920,iw)':h='min(1080,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2"
        $options += @('-map', "0:$($picture.index)", '-vf', $scale, '-c:v', 'libx264',
            '-preset', 'fast', '-crf', '21', '-pix_fmt', 'yuv420p', '-movflags', '+faststart')
        if ($sound) {
            $options += @('-map', "0:$($sound.index)", '-c:a', 'aac', '-b:a', '192k',
                '-ar', '48000', '-ac', [string][Math]::Min(2, $sound.channels))
        }
    } else {
        $extension = '.wav'
        $options += @('-map', "0:$($sound.index)", '-c:a', 'pcm_s16le',
            '-ar', '48000', '-ac', [string][Math]::Min(2, $sound.channels))
    }

    $base = [System.IO.Path]::GetFileNameWithoutExtension($source.Name) + '_vtx_proxy'
    $temporary = Join-Path $targetDirectory ('.vtx-' + [guid]::NewGuid().ToString('N') + $extension)
    try {
        & $encoder @options $temporary
        if ($LASTEXITCODE -ne 0) { throw "Could not convert $($source.Name)." }

        $destination = Join-Path $targetDirectory ($base + $extension)
        for ($copy = 2; Test-Path -LiteralPath $destination; $copy++) {
            $destination = Join-Path $targetDirectory ("$base-$copy" + $extension)
        }
        [System.IO.File]::Move($temporary, $destination)
        Get-Item -LiteralPath $destination
    } finally {
        if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary }
    }
}
