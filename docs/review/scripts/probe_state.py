r"""Read-only state probe for the empirical thermal-mode review.

Run ELEVATED (through xps-helper privileged-run) so the BIOS attribute
interface and the Intel DPTF WMI zones are readable. Prints one JSON document.

Usage (from the repo root, unelevated):
    $p = (Resolve-Path '.venv\Scripts\xps-helper.exe').Path
    & $p privileged-run -- <python.exe> <this script>
"""

from __future__ import annotations

import ctypes
import datetime
import json
import subprocess
import sys

REPO = r"C:\Users\Stark-Laptop\Desktop\XPS-Helper"
sys.path.insert(0, REPO + r"\src")


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def ps(script: str, timeout: int = 60):
    """Run one PowerShell command and return (exit, stdout, stderr)."""
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except Exception as exc:  # noqa: BLE001
        return None, "", repr(exc)


def main() -> int:
    out: dict = {"timestamp_utc": now()}
    try:
        out["elevated"] = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception as exc:  # noqa: BLE001
        out["elevated"] = f"unknown: {exc!r}"

    # -- thermal mode (Dell ACPI-WMI USTT via root\wmi :: BFn) --------------
    try:
        from xpshelper import thermal

        tables = thermal.read_thermal_mode()
        out["thermal"] = tables.as_dict()
    except Exception as exc:  # noqa: BLE001
        out["thermal_error"] = repr(exc)

    # -- charge setting (BIOS WMI-ACPI attribute interface) -----------------
    try:
        from xpshelper.backends.wmi_bios import WmiBiosBackend

        bios = WmiBiosBackend()
        bios.refresh()
        cc = bios.read_charge_config()
        out["charge"] = cc.to_dict() if cc else None
        out["charge_last_error"] = bios.last_error
        # Raw current values of the attributes that make up the charge config.
        try:
            entries = {e.get("name") or e.get("Name"): e for e in bios._entries()}  # noqa: SLF001
            raw: dict = {}
            for name in ("PrimaryBattChargeCfg", "CustomChargeStart", "CustomChargeStop"):
                e = entries.get(name)
                if e:
                    raw[name] = e.get("current") or e.get("CurrentValue")
            out["charge_raw_attributes"] = raw
        except Exception as exc:  # noqa: BLE001
            out["charge_raw_error"] = repr(exc)
    except Exception as exc:  # noqa: BLE001
        out["charge_error"] = repr(exc)

    # -- telemetry: Intel DPTF zones + ACPI zones --------------------------
    try:
        from xpshelper.backends.wmi import WmiTelemetryBackend

        tel = WmiTelemetryBackend(timeout=40)
        rawtel = tel.refresh()
        out["esif_zones"] = rawtel.esif_zones
        out["esif_count"] = len(rawtel.esif_zones)
        out["acpi_thermal"] = rawtel.acpi_thermal
        out["battery"] = len(rawtel.battery)
        out["telemetry_error"] = tel.last_error
    except Exception as exc:  # noqa: BLE001
        out["telemetry_error"] = repr(exc)

    # -- independent PowerShell triangulation of the Esif provider ---------
    rc, stdout, stderr = ps(
        r"""
$ErrorActionPreference = 'SilentlyContinue'
$r = [ordered]@{}
try { $r.esif_count = @(Get-CimInstance -Namespace 'root/wmi' -ClassName 'EsifDeviceInformation' -ErrorAction Stop).Count } catch { $r.esif_error = "$($_.Exception.Message)" }
try { $r.esif_instances = @(Get-CimInstance -Namespace 'root/wmi' -ClassName 'EsifDeviceInformation' -ErrorAction SilentlyContinue | Select-Object InstanceName,Active,Temperature,Power,Ac0TripPoint,CrtTripPoint) } catch { }
try { $r.acpi_zone_count = @(Get-CimInstance -Namespace 'root/wmi' -ClassName 'MSAcpi_ThermalZoneTemperature' -ErrorAction SilentlyContinue).Count } catch { }
try { $r.esif_providers = @(Get-CimInstance -Namespace 'root/cimv2' -ClassName '__Win32Provider' -ErrorAction SilentlyContinue | Where-Object { $_.Name -match 'Esif|DPTF|Dynamic|Intel' } | Select-Object Name,CLSID) } catch { }
try { $r.dptf_devices = @(Get-PnpDevice -ErrorAction SilentlyContinue | Where-Object { $_.FriendlyName -match 'Dynamic Tuning' } | Select-Object Status,Class,FriendlyName,InstanceId) } catch { }
try { $r.wmi_providers_root = @(Get-CimInstance -Namespace 'root/wmi' -ClassName '__Win32Provider' -ErrorAction SilentlyContinue | Select-Object Name) } catch { }
try { $r.wmi_providers_cimv2_all = @(Get-CimInstance -Namespace 'root/cimv2' -ClassName '__Win32Provider' -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name) } catch { }
# The legacy DCOM stack is a separate provider path; the project has already been
# bitten by a class reachable over only one of the two stacks.
$r.esif_classic_count = $null
try { $r.esif_classic_count = @(Get-WmiObject -Namespace 'root/wmi' -Class 'EsifDeviceInformation' -ErrorAction Stop).Count } catch { $r.esif_classic_error = "$($_.Exception.Message)" }
$r.esif_classic_instances = @()
try { $r.esif_classic_instances = @(Get-WmiObject -Namespace 'root/wmi' -Class 'EsifDeviceInformation' -ErrorAction SilentlyContinue | Select-Object InstanceName,Active,Temperature,Power) } catch { }
try { $r.boot = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToString('o') } catch { }
$r | ConvertTo-Json -Compress -Depth 5
"""
    )
    if stdout:
        try:
            out["powershell_probe"] = json.loads(stdout.splitlines()[-1])
        except Exception:  # noqa: BLE001
            out["powershell_probe_raw"] = stdout[-2000:]
    else:
        out["powershell_probe_error"] = {"rc": rc, "stderr": stderr[:1000]}

    # -- OS power plan ------------------------------------------------------
    rc, stdout, _ = ps("powercfg /getactivescheme")
    out["active_power_scheme"] = stdout

    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
