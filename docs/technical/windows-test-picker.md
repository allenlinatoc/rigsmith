# Windows elevated test picker

The picker runs a single reviewed fixture in a 64-bit Windows PowerShell 5.1 process with Administrator privileges. The launcher owns the two menu entries and their expected outputs. The operator supplies one number. Adding a script to the directory leaves the menu unchanged.

[Run the picker](../guides/windows-test.md) | [Documentation index](../README.md)

## Startup and consent

The [console command](../guides/windows-test.md) checks the digest of [ProjectTestStartup.txt](../../tools/scripts/ProjectTestStartup.txt) before starting PowerShell. It records the session type, existing PowerShell process IDs and a comparison hash for [the junction test file](../../tests/test_tempfolder_junction_recovery.py). The console compares that file before and after the run. It never runs it as a fixture.

The startup script checks the host, arguments and encoded command. `Assert-Host` verifies that the system and component-store paths identify the same reviewed PowerShell executable. `Get-VerifiedFile` holds file handles open and checks the launcher identity and digest. Startup executes the verified bytes in memory.

[Invoke-ProjectTestAsAdmin.ps1](../../tools/scripts/Invoke-ProjectTestAsAdmin.ps1) checks the startup command and both catalog entries before requesting elevation. An Administrator session goes straight to the menu. In an ordinary session, `Invoke-Elevation` starts a second picker with `runas`. That process repeats verification and must have an Administrator token. Declining consent maps Windows error 1223 to launcher exit 124.

### Working directories

`Assert-StartDirectory` checks both the PowerShell location and the process working directory. Each must match the reviewed checkout. On the consent path Windows may supply `C:\Windows\System32` for either location. After verifying the launcher, `Restore-CheckoutDirectory` resets both locations to the checkout and repeats the strict check before handing control to the launcher.

## Selection and worker lifetime

1. `Invoke-Picker` reads one line. Zero, an empty line or end of input cancels with 120. Invalid input returns 121. For a valid choice it rechecks the entire menu and compares the count, names, file identities and digests against the first read.
2. `Invoke-SelectedTest` passes the selected entry's verified bytes to a child PowerShell process. `Invoke-Child` waits for termination and checks the captured output against the expected line, including its trailing CRLF, and the corresponding process exit code. A mismatch returns 121.
3. If waiting throws, the launcher checks whether the process already exited. It can stop a running fixture. It waits for an elevated picker to finish its own cleanup because that picker may still own a worker. A launch or wait failure returns 122.
4. `Invoke-Child` disposes the child process and `Invoke-ProjectTest` closes the pinned handles. A cleanup failure takes precedence and returns 123. The console can still report a confirmed fixture outcome separately.

## How the initiating console decodes the result

After consent the elevated picker sends a numeric report through its process exit code. `Read-Report` in the initiating picker accepts only the defined values. For example, `32007` identifies the deliberate failure fixture and its expected exit 7. The console displays [the public result](../guides/windows-test.md#interpret-the-result).

| Fixture | Expected marker and exit | Confirmed | Confirmed with cleanup failure | Selected without a test exit |
| --- | --- | --- | --- | --- |
| [01-Success.ps1](../../tests/admin/01-Success.ps1) | `Reviewed success test`, 0 | 31000 | 41000 | 51121, 51122, 51123 |
| [02-Failure.ps1](../../tests/admin/02-Failure.ps1) | `Reviewed deliberate failure test`, 7 | 32007 | 42007 | 52121, 52122, 52123 |

For a selection without a test exit, the final three digits give the launcher status. The decoder also passes through public statuses 120 to 124. An unknown report yields 121.

### Refusal stages

When verification throws before selection on the consent path, the initiating picker prints `Refused at` with the stage and returns 121. A direct refusal can return 121 without a stage.

| Internal code | Check that failed |
| --- | --- |
| 60101 | Host arguments or Administrator token |
| 60102 | Working directory |
| 60103 | Startup command verification |
| 60104 | Windows host verification |
| 60105 | Launcher identity or digest |
| 60106 | Launcher initialization |
| 60107 | Launcher startup check |
| 60108 | Initial catalog verification |
| 60109 | Menu input or selection |
| 60110 | Catalog verification after selection |

## Maintaining the launcher

Keep the [console command](../guides/windows-test.md), startup text and launcher consistent when a reviewed input changes. The launcher pins the startup digest, and the command pins both digests. The checkout and fixture identities also bind the picker to the reviewed files. A byte-identical replacement can change a file identity.

[Focused tests](../../tests/test_elevated_project_test.py) cover the guide's digest values and refusal filter, the two working directories, file replacement, single selection, process shutdown and report translation. Process doubles and inert workers let contributors exercise those paths without a consent prompt.
