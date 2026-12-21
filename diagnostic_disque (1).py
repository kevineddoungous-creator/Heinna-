#!/usr/bin/env python3
"""Diagnostic de disque externe, en LECTURE SEULE (Windows, macOS, Linux)."""
import ctypes
import os
import platform
import plistlib
import re
import shutil
import subprocess
import time
from pathlib import Path

rapport = []
alertes = []


def noter(texte):
    print(texte)
    rapport.append(texte)


def lancer(titre, commande):
    noter(f"\n=== {titre} ===")
    try:
        r = subprocess.run(commande, capture_output=True, text=True,
                           encoding="utf-8" if os.name == "nt" else None,
                           errors="replace", timeout=90)
        sortie = (r.stdout + r.stderr).strip()
        noter(sortie or "(aucun résultat)")
        return sortie
    except FileNotFoundError:
        noter(f"Outil absent : {commande[0]}")
    except subprocess.TimeoutExpired:
        noter("Pas de réponse après 90 s (possible signe d'un disque défaillant).")
        alertes.append(f"« {titre} » n'a pas répondu à temps.")
    except OSError as erreur:
        noter(f"Impossible de lancer la commande : {erreur}")
    return ""


def powershell(titre, script):
    utf8 = "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
    lancer(titre, ["powershell", "-NoProfile", "-Command", utf8 + script])


def windows():
    powershell("Disques vus par Windows",
               "Get-Disk | Format-List Number,FriendlyName,BusType,Size,"
               "PartitionStyle,OperationalStatus,HealthStatus")
    powershell("État physique",
               "Get-PhysicalDisk | Format-Table FriendlyName,MediaType,"
               "HealthStatus,OperationalStatus -AutoSize")
    powershell("Volumes", "Get-Volume | Format-Table -AutoSize")
    powershell("Périphériques en erreur",
               "Get-PnpDevice -PresentOnly | Where-Object Status -ne 'OK' | "
               "Format-Table Class,FriendlyName,Status -AutoSize")
    powershell("Erreurs disque récentes",
               "Get-WinEvent -FilterHashtable @{LogName='System';"
               "ProviderName='disk','Ntfs','USBSTOR'} -MaxEvents 20 | "
               "Format-List TimeCreated,Id,Message")


def macos():
    lancer("Disques vus par macOS", ["diskutil", "list"])
    lancer("Périphériques USB", ["system_profiler", "SPUSBDataType"])
    lancer("Périphériques USB (macOS récent)", ["system_profiler", "SPUSBHostDataType"])


def linux():
    lancer("Disques et partitions",
           ["lsblk", "-o", "NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,MODEL,TRAN"])
    lancer("Périphériques USB", ["lsusb"])
    lancer("Messages du noyau (sudo parfois requis)", ["dmesg", "--level=err,warn"])


def est_admin():
    if os.name == "nt":
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    return os.geteuid() == 0


def trouver_smartctl():
    defaut = Path(os.environ.get("ProgramFiles", "")) / "smartmontools/bin/smartctl.exe"
    return shutil.which("smartctl") or (str(defaut) if defaut.is_file() else None)


def smart():
    noter("\n=== Santé SMART ===")
    outil = trouver_smartctl()
    if not outil:
        noter("smartctl absent : installez 'smartmontools' puis relancez.")
        alertes.append("Santé SMART non testée (smartmontools absent).")
        return
    disques = lancer("Disques détectés par smartctl", [outil, "--scan"])
    for ligne in disques.splitlines():
        args = ligne.split("#")[0].split()
        if not args or not args[0].startswith("/") and os.name != "nt":
            continue
        sortie = lancer(f"SMART {args[0]}", [outil, "-H", "-A", *args])
        if "Unknown USB bridge" in sortie:
            sortie = lancer(f"SMART {args[0]} (mode USB)",
                            [outil, "-H", "-A", "-d", "sat", args[0]])
        if "FAILED" in sortie:
            alertes.append(f"{args[0]} : SMART signale une défaillance. Sauvegardez vite.")
        elif "PASSED" not in sortie and "Health Status: OK" not in sortie:
            alertes.append(f"{args[0]} : état SMART illisible.")
        for attribut in ("Reallocated_Sector_Ct", "Current_Pending_Sector"):
            trouve = re.search(attribut + r".*\s(\d+)\s*$", sortie, re.M)
            if trouve and int(trouve.group(1)) > 0:
                alertes.append(f"{args[0]} : {attribut} = {trouve.group(1)} (secteurs abîmés).")


def taille_disque(chemin):
    if os.name == "nt":
        numero = chemin.upper().split("PHYSICALDRIVE")[-1]
        r = subprocess.run(["powershell", "-NoProfile", "-Command",
                            f"(Get-Disk -Number {int(numero)}).Size"],
                           capture_output=True, text=True)
        return int(r.stdout.strip())
    if platform.system() == "Darwin":
        r = subprocess.run(["diskutil", "info", "-plist", chemin], capture_output=True)
        return plistlib.loads(r.stdout)["TotalSize"]
    with open(chemin, "rb") as f:
        return f.seek(0, os.SEEK_END)


def test_surface():
    exemple = {"Windows": r"\\.\PhysicalDrive1", "Darwin": "/dev/rdisk2"}.get(
        platform.system(), "/dev/sdb")
    noter("\n=== Test de surface (lecture seule) ===")
    print("Sauvegardez d'abord vos fichiers importants s'ils sont accessibles.")
    print("Ce test peut durer des heures et fatiguer un disque abîmé. Ctrl+C l'arrête.")
    chemin = input(f"Disque externe à lire (ex. {exemple}), Entrée pour passer : ").strip()
    if not chemin:
        noter("Test non effectué.")
        return
    bloc, position, erreurs, lents = 1024 * 1024, 0, 0, 0
    try:
        taille = taille_disque(chemin)
        fd = os.open(chemin, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except (OSError, ValueError, KeyError) as e:
        noter(f"Impossible d'ouvrir {chemin} : {e}")
        alertes.append("Test de surface impossible.")
        return
    try:
        while position < taille and erreurs < 20:
            debut = time.monotonic()
            try:
                os.lseek(fd, position, os.SEEK_SET)
                if not os.read(fd, min(bloc, taille - position)):
                    raise OSError("lecture interrompue")
            except OSError as e:
                erreurs += 1
                noter(f"\nErreur de lecture à {position / 1e9:.3f} Go : {e}")
            if time.monotonic() - debut > 2:
                lents += 1
            position += bloc
            if position % (200 * bloc) == 0:
                print(f"\r{100 * position / taille:.1f} %", end="", flush=True)
    except KeyboardInterrupt:
        noter("\nTest interrompu.")
    finally:
        os.close(fd)
    lu = min(position, taille)
    noter(f"\nLu : {lu / 1e9:.2f} Go sur {taille / 1e9:.2f} Go, "
          f"{erreurs} erreur(s), {lents} zone(s) lente(s).")
    if erreurs or lents:
        alertes.append("Le test de surface a trouvé des zones à problème.")
    if lu < taille:
        alertes.append("Test de surface incomplet.")


if __name__ == "__main__":
    systeme = platform.system()
    noter(f"Diagnostic sur {systeme} {platform.release()}")
    if not est_admin():
        noter("ATTENTION : sans droits administrateur, des informations manqueront.")
    {"Windows": windows, "Darwin": macos, "Linux": linux}.get(
        systeme, lambda: noter("Système non pris en charge."))()
    smart()
    test_surface()
    noter("\n=== RÉSUMÉ ===")
    for alerte in alertes:
        noter("- " + alerte)
    if not alertes:
        noter("Aucune alerte automatique. Cela ne garantit pas que le disque est sain.")
    fichier = Path.home() / "rapport_disque.txt"
    fichier.write_text("\n".join(rapport), encoding="utf-8")
    print(f"\nRapport enregistré dans : {fichier}")
    if os.name == "nt":
        input("Appuyez sur Entrée pour fermer...")
