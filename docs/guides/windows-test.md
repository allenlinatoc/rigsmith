# Run a Windows test as Administrator

Use this menu to run one of two sample scripts and see how Rigsmith handles success or a deliberate failure. Each run lets you choose once.

## Before you start

Use the original `C:\vscode\rigsmith` checkout on the Windows machine where you reviewed the [startup command](../../tools/scripts/ProjectTestStartup.txt), [launcher](../../tools/scripts/Invoke-ProjectTestAsAdmin.ps1) and [sample scripts](../../tests/admin/). Keep a trusted copy of the command below outside the checkout. If you copied the project, replaced a script or updated Windows PowerShell, review the files and their identities again before running the command.

## Run a sample

1. Open a 64-bit Windows PowerShell 5.1 console with `powershell.exe -NoProfile`. Change to the project folder with `Set-Location C:\vscode\rigsmith`.
2. Paste the entire command from your trusted copy into that console. Keep the original window open. Running the launcher file directly skips the required startup steps.

<details>
<summary>Show the PowerShell command for review</summary>

```powershell
& {
    if ($args.Count) { throw 'No arguments accepted' }
    $ErrorActionPreference = 'Stop'
    $root = 'C:\vscode\rigsmith'
    if ($PWD.Path -cne $root) { throw 'Wrong checkout' }
    $reviewedHash = '0B00E915B280A6E384C96EE9E80FBB362F6C495E6F78EBB70E998DF8448CDDEA'
    $startupHash = '8A16BAD0147971F9AAC1378040DDC30AAA7DBBB4545DE298AA2A7521643B3DC0'
    $bytes = [IO.File]::ReadAllBytes("$root\tools\scripts\ProjectTestStartup.txt")
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $actual = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '')
        if ($actual -cne $startupHash) { throw 'Startup text changed' }
    } finally { $sha.Dispose() }
    $header = "`$reviewedHash='$reviewedHash';`$startupHash='$startupHash';`$afterConsent=`$false;"
    $code = $header + [Text.Encoding]::UTF8.GetString($bytes)
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($code))
    $principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
    $admin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    $sentinel = "$root\tests\test_tempfolder_junction_recovery.py"
    $before = (Get-FileHash -LiteralPath $sentinel -Algorithm SHA256).Hash
    $existing = @(Get-Process -Name powershell | ForEach-Object { $_.Id })
    $started = [DateTime]::UtcNow.ToString('o')
    $evidence = @()
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
    $start.WorkingDirectory = $root
    $start.Arguments = "-NoProfile -EncodedCommand $encoded"
    $start.UseShellExecute = $false
    $start.RedirectStandardOutput = $true
    $picker = [Diagnostics.Process]::Start($start)
    try {
        $line = ''
        while (($character = $picker.StandardOutput.Read()) -ge 0) {
            [Console]::Write([char]$character)
            if ($character -eq 10) {
                $line = $line -creplace '^0\. Cancel\. Choose once: ', ''
                if ($line -cmatch '^Refused at 601(0[1-9]|10) - [A-Za-z, ]+$' -or
                    $line -cmatch '^(01-Success|02-Failure)\.ps1 markers=\d+ test exit=-?\d*$' -or
                    $line -cin 'Reviewed success test','Reviewed deliberate failure test') {
                    $evidence += $line
                }
                $line = ''
            } elseif ($character -ne 13 -and $line.Length -lt 256) {
                $line += [char]$character
            }
        }
        $picker.WaitForExit()
        $status = $picker.ExitCode
    } finally { $picker.Dispose() }
    $LASTEXITCODE = $status
    $newIds = @(Get-Process -Name powershell | Where-Object { $_.Id -notin $existing } | ForEach-Object { $_.Id })
    $after = (Get-FileHash -LiteralPath $sentinel -Algorithm SHA256).Hash
    [Console]::Write('How many UAC prompts did you see? (0, 1, 2+, or Enter for unknown) ')
    $prompts = [Console]::ReadLine()
    if ($prompts -cnotin '0','1','2+') { $prompts = 'unknown' }
    '--- BEGIN PROJECT TEST ---'
    "UTC=$started Administrator=$admin UAC observed=$prompts"
    "Launcher SHA256=$reviewedHash"
    "Startup SHA256=$startupHash"
    if ($evidence.Count) { $evidence } else { 'No test report received' }
    "Launcher exit=$status"
    "Sentinel before=$before"
    "Sentinel after=$after"
    "Sentinel unchanged=$($before -ceq $after)"
    "New PowerShell PIDs at return=[$($newIds -join ', ')]"
    '--- END PROJECT TEST ---'
}
```

</details>

3. If Windows asks whether to allow Windows PowerShell to make changes, choose **Yes** to continue or **No** to cancel. An Administrator console opens the menu directly. Decline any unexpected prompt.
4. Check that the menu shows `C:\vscode\rigsmith\tests\admin`. Enter `1` for the success example or `2` for the deliberate failure. To cancel, enter `0` or press Enter without typing a number.
5. Return to the original console. When asked how many permission prompts you saw, enter `0`, `1` or `2+`. Press Enter if you're unsure.

## Interpret the result

Find `Launcher exit` in the original console. For example, if you chose `1`, look for `Reviewed success test` and `Launcher exit=0`.

| Your choice | What to expect |
| --- | --- |
| `1` | The success example finishes with exit 0. |
| `2` | The second example fails on purpose. Expect `Reviewed deliberate failure test` and exit 7. |
| Cancel at the menu | No script runs. The launcher returns 120. |
| Decline the Windows prompt | The menu stays closed. The launcher returns 124. |

To run another sample, repeat the command from the original console.

## If the menu doesn't open or the run stops

- **Wrong checkout** — Check the current folder with `Get-Location`. Open the original checkout at the path above.
- **Invalid choice** — Start again and enter a single menu number.
- **Startup text changed** or **Refused** — Stop and review the named file or location. Keep the original command and its saved values until you have reviewed the change.
- **The window closed without a report** — Check the original console for an error. If a worker may still be running, confirm it has stopped before retrying.

[Launcher diagnostics](../technical/windows-test-picker.md) · [Documentation index](../README.md)
