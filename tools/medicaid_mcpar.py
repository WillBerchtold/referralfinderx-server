"""Write tools/sources/medicaid-mcpar-2025.json: the plans of each comprehensive Medicaid managed care program, as
the states list them in their Managed Care Program Annual Reports (MCPAR) for performance year 2025.

    python3 tools/medicaid_mcpar.py --src DIR

DIR holds mcpars-reports-by-performance-year2025.zip (Medicaid.gov, "Public access to state-submitted MCPARs"; its
checksum is checked first). Each report is a PDF the federal reporting tool generates; the plans are read from its
"Add plans (A.7)" table with pdftotext (Poppler), which must be installed. Nothing is downloaded.

PROGRAMS names, for each comprehensive program of the 2024 national table (Medicaid.gov Managed Care Enrollment by
Program and Plan, the table tools/build_insurers.py reads), the 2025 reports that cover it. An empty list: the
state filed no 2025 report for the program, and the 2024 table stays its source. tools/build_insurers.py reads the
output: a program with 2025 reports takes their plans in place of its 2024 plans.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "tools" / "sources" / "medicaid-mcpar-2025.json"
BUNDLE = {"file": "mcpars-reports-by-performance-year2025.zip",
          "url": "https://www.medicaid.gov/medicaid/downloads/mcpars-reports-by-performance-year2025.zip",
          "sha256": "9a244d321765504adb54f8f1308417652b0912014f16fdd7e72dd04bcdc5a037"}
R = "_MCPAR_2025"
# (state as the 2024 table spells it, the 2024 comprehensive program) -> the 2025 reports (file names without
# "_MCPAR_2025.pdf") that cover it. Reports for dental, behavioral-only, pharmacy, care-management and primary care
# case management programs, and the Florida reports for contracts that ended 31 January 2025, are not used.
PROGRAMS = {
    ("Arizona", "Arizona Health Care Cost Containment System (Comprehensive MCO + MLTSS)"):
        ["Arizona_ AHCCCS Complete Care (ACC)", "Arizona_ Long Term Care (LTC)",
         "Arizona_ Comprehensive Health Plan (CHP)"],
    ("Arkansas", "PASSE (Comprehensive MCO + MLTSS)"): ["Arkansas_ Provider Led Arkansas Shared Savings Entity (PASSE)"],
    ("California", "County Organized Health Systems Model (Comprehensive MCO + MLTSS)"):
        ["California_ Medi-Cal Managed Care program (MCMC)"],
    ("California", "Geographic Managed Care Model (Comprehensive MCO + MLTSS)"):
        ["California_ Medi-Cal Managed Care program (MCMC)"],
    ("California", "Regional Model (Comprehensive MCO)"): ["California_ Medi-Cal Managed Care program (MCMC)"],
    ("California", "Senior Care Action Network (Comprehensive MCO + MLTSS)"):
        ["California_ Medi-Cal Managed Care program (MCMC)"],
    ("California", "Single-Plan Model (Comprehensive MCO + MLTSS)"): ["California_ Medi-Cal Managed Care program (MCMC)"],
    ("California", "Two-Plan Model (Comprehensive MCO + MLTSS)"): ["California_ Medi-Cal Managed Care program (MCMC)"],
    ("Delaware", "Diamond State Health Plan & Diamond State Health Plan Plus (Comprehensive MCO + MLTSS)"): [],
    ("District of Columbia", "Child and Adolescent Supplemental Security Income Program (Comprehensive MCO)"):
        ["District of Columbia_ Child and Adolescent Supplemental Security Income Program (CASSIP)"],
    ("District of Columbia", "District Dual Choice (Comprehensive MCO + MLTSS)"):
        ["District of Columbia_ DC Dual Choice D-SNP"],
    ("District of Columbia", "Medicaid Managed Care Program (Comprehensive MCO)"):
        ["District of Columbia_ District of Columbia Healthy Families Program (DCHFP)"],
    ("Florida", "Statewide Medicaid Managed Care - MMA + LTSS (Comprehensive MCO + MLTSS)"):
        ["Florida_ MMA+CIDD or LTC Services", "Florida_ LTC Plus"],
    ("Florida", "Statewide Medical Managed Care - MMA Only (Comprehensive MCO)"):
        ["Florida_ Managed Medical Assistance Program (MMA)"],
    ("Georgia", "Georgia Families (Comprehensive MCO)"): ["Georgia_ Georgia Families"],
    ("Georgia", "Georgia Families 360 (Comprehensive MCO)"): ["Georgia_ Georgia Families 360"],
    ("Georgia", "Georgia Pathways to Coverage (Comprehensive MCO)"): ["Georgia_ Pathways to Coverage"],
    ("Hawaii", "Med-QUEST (Comprehensive MCO + MLTSS)"): ["Hawaii_ Hawaii's QUEST Integration"],
    ("Idaho", "Idaho Medicaid Plus (Comprehensive MCO + MLTSS)"): [],
    ("Idaho", "Medicare/Medicaid Coordinated Plan (Comprehensive MCO + MLTSS)"): [],
    ("Illinois", "HealthChoice Illinois (Comprehensive MCO + MLTSS)"): ["Illinois_ HealthChoice Illinois (HCI)"],
    ("Illinois", "HealthChoice Illinois - Managed Long Term Services and Supports (Comprehensive MCO + MLTSS)"):
        ["Illinois_ HealthChoice Illinois (HCI)"],
    ("Indiana", "Healthy Indiana Plan (Comprehensive MCO)"): ["Indiana_ Healthy Indiana Plan (HIP)"],
    ("Indiana", "Hoosier Care Connect (Comprehensive MCO)"): [],
    ("Indiana", "Hoosier Healthwise (Comprehensive MCO)"): ["Indiana_ Hoosier HealthWise (HHW)"],
    ("Indiana", "PathWays for Aging (Comprehensive MCO + MLTSS)"): ["Indiana_ Pathways for Aging"],
    ("Iowa", "IA Health Link (Comprehensive MCO + MLTSS)"): ["Iowa_ Health Link"],
    ("Kansas", "KanCare (Comprehensive MCO + MLTSS)"): ["Kansas_ KanCare"],
    ("Kentucky", "Kentucky Managed Care Organization Program (Comprehensive MCO)"):
        ["Kentucky_ Kentucky Managed Care Organization Program (KYMCO)"],
    ("Louisiana", "Healthy Louisiana (Comprehensive MCO)"): ["Louisiana_ Healthy Louisiana"],
    ("Maryland", "HealthChoice (Comprehensive MCO)"): ["Maryland_ HealthChoice"],
    ("Massachusetts", "Accountable Care Partnership Plans (Comprehensive MCO)"):
        ["Massachusetts_ Accountable Care Organization Partnership Plan (ACPP)"],
    ("Massachusetts", "Managed Care Organization (Comprehensive MCO)"): ["Massachusetts_ MCO Program"],
    ("Massachusetts", "Senior Care Options (Comprehensive MCO + MLTSS)"): ["Massachusetts_ Senior Care Options (SCO)"],
    ("Michigan", "Comprehensive Health Care Program (Comprehensive MCO)"):
        ["Michigan_ Comprehensive Health Care Program (CHCP)"],
    ("Michigan", "Healthy Michigan Plan (Comprehensive MCO)"): ["Michigan_ Comprehensive Health Care Program (CHCP)"],
    ("Minnesota", "Minnesota Senior Care Plus (Comprehensive MCO + MLTSS)"): [],
    ("Minnesota", "Minnesota Senior Health Option (Comprehensive MCO + MLTSS)"):
        ["Minnesota_ Minnesota Senior Health Options (MSHO)"],
    ("Minnesota", "Prepaid Medical Assistance Plan Plus (Comprehensive MCO + MLTSS)"): ["Minnesota_ PMAP"],
    ("Minnesota", "Special Needs Basic Care (Comprehensive MCO + MLTSS)"): ["Minnesota_ Special Needs Basic Care (SNBC)"],
    ("Mississippi", "MississippiCAN (Comprehensive MCO)"):
        ["Mississippi_ Mississippi Coordinated Access Network (MississippiCAN)"],
    ("Missouri", "MO HealthNet Managed Care/1915b (Comprehensive MCO)"): ["Missouri_ MO HealthNet Managed Care Plan"],
    ("Nebraska", "Heritage Health (Comprehensive MCO)"): ["Nebraska_Heritage Health"],
    ("Nevada", "Mandatory Health Maintenance Program (Comprehensive MCO)"):
        ["Nevada_ Nevada Mandatory Health Maintenance Program"],
    ("New Hampshire", "New Hampshire Medicaid Care Management (Comprehensive MCO)"):
        ["New Hampshire_ Medicaid Care Management (MCM)"],
    ("New Jersey", "FIDE SNP (Comprehensive MCO + MLTSS)"): [],
    ("New Jersey", "New Jersey Family Care (Comprehensive MCO + MLTSS)"):
        ["New Jersey_ NJ Family Care Acute Care", "New Jersey_ NJ Family Care MLTSS"],
    ("New Mexico", "Turquoise Care (Comprehensive MCO + MLTSS)"): ["New Mexico_ New Mexico Turquoise Care"],
    ("New York", "FIDA-IDD (Comprehensive MCO + MLTSS)"): [],
    ("New York", "Health and Recovery Plans (Comprehensive MCO)"): [],
    ("New York", "Medicaid Advantage Plus (Comprehensive MCO + MLTSS)"): [],
    ("New York", "Medicaid Managed Care (Comprehensive MCO)"): [],
    ("North Carolina", "BH I/DD Tailored Plan (Comprehensive MCO + MLTSS)"): ["North Carolina_ BH IDD Tailored Plan"],
    ("North Carolina", "Standard Plan (Comprehensive MCO + MLTSS)"): ["North Carolina_ Standard Plan"],
    ("North Dakota", "ND Medicaid Expansion (Comprehensive MCO)"): ["North Dakota_ ND Medicaid Expansion"],
    ("Ohio", "MyCare Ohio Opt-Out Program (Comprehensive MCO + MLTSS)"):
        ["Ohio_ MyCare Ohio, Ohio's Integrated Care Delivery System (MCOP)"],
    ("Ohio", "Ohio Medicaid Managed Care Program (Comprehensive MCO)"):
        ["Ohio_ Ohio Medicaid Managed Care Program (MMC)"],
    ("Oklahoma", "SoonerSelect Health Plan (Comprehensive MCO)"): ["Oklahoma_ SoonerSelect Medical"],
    ("Oregon", "OHP - Oregon Health Plan (Comprehensive MCO + MLTSS)"): [],
    ("Pennsylvania", "Community HealthChoices (Comprehensive MCO + MLTSS)"):
        ["Pennsylvania_ Community HealthChoices (CHC)"],
    ("Pennsylvania", "Physical Health HealthChoices (Comprehensive MCO)"):
        ["Pennsylvania_ Physical HealthChoices (PH-HC)"],
    ("Puerto Rico", "Comprehensive MCO (Comprehensive MCO)"): ["Puerto Rico_ The Vital Government Health Plan"],
    ("Puerto Rico", "Comprehensive MCO - Medicare Platino (Comprehensive MCO)"):
        ["Puerto Rico_ Platino_ Dual-Special Needs Plan (D-SNP)"],
    ("Rhode Island", "Rite Care, Rhody Health Partners, and Medicaid Expansion (Comprehensive MCO)"):
        ["Rhode Island_ RIteCare MCO"],
    ("South Carolina", "South Carolina Managed Care Organizations (Comprehensive MCO)"):
        ["South Carolina_ Healthy Connections Choices"],
    ("Tennessee", "TennCare III (Comprehensive MCO + MLTSS)"): [],
    ("Texas", "STAR (Comprehensive MCO)"): ["Texas_ STAR"],
    ("Texas", "STAR HEALTH (Comprehensive MCO + MLTSS)"): ["Texas_ STAR Health"],
    ("Texas", "STAR Kids (Comprehensive MCO + MLTSS)"): ["Texas_ STAR Kids"],
    ("Texas", "STAR+PLUS (Comprehensive MCO + MLTSS)"): ["Texas_ STAR+PLUS"],
    ("Utah", "Choice of Health Care Delivery (Comprehensive MCO)"): ["Utah_ UT ACO"],
    ("Utah", "UNI HOME (Comprehensive MCO)"): ["Utah_ Utah Healthy Outcomes for Medical Excellence (HOME)"],
    ("Utah", "Utah Medicaid Integrated Care (Comprehensive MCO)"): ["Utah_ Utah Medicaid Integrated Counties (UMIC)"],
    ("Vermont", "Global Commitment to Health Demonstration (Comprehensive MCO + MLTSS)"):
        ["Vermont_ Vermont Global Commitment to Health"],
    ("Virginia", "Commonwealth Coordinated Care Plus (Comprehensive MCO + MLTSS)"):
        ["Virginia_ Cardinal Care Managed Care"],
    ("Virginia", "Medallion 4.0 (Comprehensive MCO)"): ["Virginia_ Cardinal Care Managed Care"],
    ("Washington", "Apple Health/Healthy Options Health Homes Program (Comprehensive MCO)"):
        ["Washington_ Apple Health Integrated Foster Care (IFC)"],
    ("Washington", "Fully Integrated Managed Care (Comprehensive MCO)"):
        ["Washington_ Apple Health Integrated Managed Care (IMC)"],
    ("West Virginia", "Mountain Health Promise (Comprehensive MCO)"): ["West Virginia_ Mountain Heath Promise (MHP)"],
    ("West Virginia", "Mountain Health Trust (Comprehensive MCO)"): ["West Virginia_ Mountain Health Trust (MHT)"],
    ("Wisconsin", "BadgerCare Plus (Comprehensive MCO)"): ["Wisconsin_ BadgerCare Plus"],
    ("Wisconsin", "SSI Managed Care (Comprehensive MCO)"): ["Wisconsin_ SSI"],
    ("Wisconsin", "Wisconsin Partnership Program (Comprehensive MCO + MLTSS)"): ["Wisconsin_ Family Care Partnership"],
}

# A plan the 2025 report names differently from the 2024 table (a prefix, a legal name, a shorter form) is listed
# under its 2024 name, so the list keeps one entry for it: (state, name in the 2025 report) -> 2024 names. One
# report entry can stand for two 2024 plans. A 2025 name not here is a plan the 2024 table did not have.
SAME_AS = {
    ("Arizona", "ACC: AZ Complete Health"): ["Arizona Complete Health - Complete Care Plan"],
    ("Arizona", "ACC: Banner University"): ["Banner University Family Care"],
    ("Arizona", "LTC: Banner University"): ["Banner University Family Care"],
    ("Arizona", "ACC: Health Choice"): ["Health Choice Arizona"],
    ("Arizona", "ACC: Mercy Care"): ["Mercy Care"],
    ("Arizona", "LTC: Mercy Care"): ["Mercy Care"],
    ("Arizona", "ACC: Molina"): ["Molina Complete Care of Arizona"],
    ("Arizona", "ACC: United Health Comm Plan"): ["UnitedHealthcare"],
    ("Arizona", "LTC: United Health Comm Plan"): ["UnitedHealthcare"],
    ("Arizona", "CHP: DCS/CHP"): ["DCS/CHP"],
    ("Arizona", "LTC: DES/DDD"): ["Arizona Division of Developmental Disabilities"],
    ("Arkansas", "Empower"): ["Empower Healthcare Solutions"],
    ("Arkansas", "Summit"): ["Summit Community Care"],
    ("California", "Community Health Group Partnership Plan"): ["Community Health Group/San Diego"],
    ("California", "Gold Coast Health Plan"): ["Gold Coast Health Plan Ventura"],
    ("California", "Kern Health Systems"): ["Kern Family Health Care"],
    ("California", "Health Net Community Solutions, Inc."): ["Health Net Community Solutions, Inc.", "Health Net/Sacramento"],
    ("California", "CalViva Health"): ["CalViva Health/Fresno", "CalViva Health Kings"],
    ("California", "Central California Alliance for Health"):
        ["Central California Alliance for Health/San Benito", "Central California Alliance for Health Merced"],
    ("District of Columbia", "MedStar Family Choice"): ["MedStar Family Choice -DC"],
    ("District of Columbia", "Wellpoint (formerly Amerigroup)"): ["Wellpoint"],
    ("Florida", "Children's Medical Services"): ["Children's Medical Services Network"],
    ("Florida", "Simply Healthcare of Florida"): ["Simply Healthcare Plans, Inc."],
    ("Hawaii", "AlohaCare"): ["AlohaCare QUEST Integration"],
    ("Hawaii", "Hawaii Medical Service Association (HMSA)"):
        ["Hawaii Medical Service Association (HMSA) QUEST Integration"],
    ("Hawaii", "Ohana Health Plan"): ["Ohana Health Plan QUEST Integration"],
    ("Illinois", "MeridianHealth"): ["Meridian Health"],
    ("Kansas", "Sunflower Health Plan"): ["Sunflower State Health Plan"],
    ("Kentucky", "Passport by Molina"): ["Molina - Managed Care Organization"],
    ("Massachusetts", "Be Healthy Partnership Plan"): ["BeHealthy Partnership Plan"],
    ("Massachusetts", "Commonwealth Care Alliance SCO"): ["Commonwealth Care Alliance"],
    ("Massachusetts", "NaviCare SCO"): ["Navicare HMO"],
    ("Massachusetts", "Senior Whole Health SCO"): ["Senior Whole Health"],
    ("Massachusetts", "Tufts Health Plan SCO"): ["Tufts Health Plan"],
    ("Massachusetts", "UnitedHealthCare SCO"): ["UnitedHealthcare"],
    ("Massachusetts", "Wellsense SCO"): ["WellSense Health Plan"],
    ("Michigan", "Blue Cross Complete"): ["Blue Cross Complete of Michigan"],
    ("Michigan", "HAP Care Source"): ["HAP CareSource"],
    ("Michigan", "United Health Care"): ["UnitedHealthcare Community Plan"],
    ("Minnesota", "Itasca Medical Center"): ["Itasca Medical Care"],
    ("Nevada", "HealthPlan of Nevada"): ["UnitedHealthcare Health Plan of Nevada"],
    ("New Hampshire", "NH Healthy Families"): ["New Hampshire Healthy Families"],
    ("New Jersey", "Aetna Better Health of New Jersey"): ["Aetna Better Health NJ"],
    ("North Carolina", "Alliance"): ["Alliance Behavioral Healthcare"],
    ("North Carolina", "Partners"): ["Partners Behavioral Health Management"],
    ("North Carolina", "Trillium"): ["Trillium Health Resources"],
    ("North Carolina", "Vaya"): ["Vaya Health"],
    ("North Carolina", "Blue Cross and Blue Shield"): ["Healthy Blue of North Carolina"],
    ("Ohio", "AmeriHealth Caritas of Ohio"): ["AmeriHealth"],
    ("Ohio", "Aetna Better Health of Ohio"): ["Aetna"],
    ("Ohio", "Buckeye Health Plan"): ["Buckeye Community Health Plan"],
    ("Pennsylvania", "Vista Healthcare DBA Keystone First and Vista Healthcare DBA AmeriHealth Caritas Pennsylvania"):
        ["Keystone First", "AmeriHealth Caritas"],
    ("Pennsylvania", "Vista Healthcare DBA Keystone First and Vista Healthcare DBA"): ["Keystone First"],
    ("Puerto Rico", "First Medical Health Plan"): ["Government Health Plan First Medical"],
    ("Puerto Rico", "MMM Multi Health"): ["Government Health Plan MMM Multi Health"],
    ("Puerto Rico", "Plan de Salud Menonita"): ["Government Health Plan de Salud Menonita"],
    ("Puerto Rico", "Triple S Salud Inc"): ["Government Health Plan Triple S Salud"],
    ("Puerto Rico", "Humana"): ["Medicare Platino - HUMANA"],
    ("Puerto Rico", "MCS Advantage"): ["Medicare Platino - MCS Advantage"],
    ("Puerto Rico", "MMM Healthcare"): ["Medicare Platino - MMM Healthcare"],
    ("Puerto Rico", "Triple S Advantage"): ["Medicare Platino - Triple S Advantage"],
    ("Rhode Island", "UnitedHealthcare of New England"): ["UnitedHealthcare of Rhode Island Community Plan"],
    ("South Carolina", "Healthy Blue Blue Choice HealthPlan of SC"): ["Healthy Blue by Blue Choice"],
    ("South Carolina", "Humana"): ["Humana Healthy Horizons"],
    ("Texas", "El Paso First Health Plans, Inc."): ["El Paso Health Plans, Inc., dba El Paso Health"],
    ("Texas", "Wellpoint Ins. Co. (Formerly Amerigroup Texas, Inc.)"): ["Wellpoint"],
    ("Texas", "Wellpoint Insurance Company (Formerly Amerigroup Texas, Inc)"): ["Wellpoint"],
    ("Texas", "Wellpoint Texas Inc (Formerly Amerigroup Texas, Inc)"): ["Wellpoint"],
    ("Texas", "Health Care Service Corp. (dba Blue Cross Blue Shield)"):
        ["Health Care Service Corporation dba Blue Cross and Blue Shield of Texas (BCBSTX)",
         "Health Care Service Corp., dba Blue Cross Blue Shield"],
    ("Texas", "Superior Health Plan, Inc."): ["Superior Health Plan, Inc.", "Superior HealthPlan, Inc."],
    ("North Dakota", "Blue Cross Blue Shield North Dakota"): ["Blue Cross Blue Shield of North Dakota"],
    ("Texas", "Superior HealthPlan"): ["Superior Health Plan"],
    ("Utah", "Integrated Care Health Choice Utah"): ["Health Choice Integrated"],
    ("Utah", "Integrated Care Healthy U"): ["Healthy U Integrated"],
    ("Utah", "Integrated Care Molina Healthcare"): ["Molina Integrated"],
    ("Utah", "Integrated Care SelectHealth Community Care"): ["Select Health Integrated"],
    ("Utah", "SelectHealth Community Care"): ["Select Health"],
    ("Utah", "Health Choice Utah"): ["Health Choice"],
    ("Utah", "Healthy Outcomes Medical Excellence (HOME)"): ["HOME"],
    ("Vermont", "Vermont Medicaid Plan"): ["Department of Vermont Health Access"],
    ("Washington", "Community Health Plan of Washington"): ["Community Health Plan"],
    ("West Virginia", "The Health Plan of West Virginia, Inc."): ["The Health Plan of WV"],
    ("West Virginia", "Aetna Better Health of West Virginia"): ["Aetna Better Health of WV"],
    ("Wisconsin", "Community Care, Inc (CCI)"): ["Community Care Health Plan"],
    ("Wisconsin", "Group Health Cooperative of South Central Wisconsin"): ["Group Health Cooperative of South Central WI"],
    ("Wisconsin", "My Choice Wisconsin (MCW)/Molina"): ["My Choice Wisconsin", "Molina Healthcare of Wisconsin, Inc."],
    ("Wisconsin", "United Health Care Community Plan (UHC)"): ["UnitedHealthcare Community Plan"],
    ("Wisconsin", "United Healthcare Community Plan (UHC)"): ["UnitedHealthcare Community Plan"],
}


def plan_names(text: str) -> list[str]:
    """The plan names of a report's "Add plans (A.7)" table, one per entry (a name the PDF wraps is joined)."""
    m = re.search(r"Add plans \(A\.7\)(.*?)(?:Add BSS entities|Section B)", text, re.S)
    if not m:
        raise SystemExit("no plan table (A.7) in the report")
    block = m.group(1)
    lines = block[block.index("Plan name"):].split("\n")
    head = lines[0]
    after = head[head.index("Plan name") + len("Plan name"):]
    start = len(head) - len(after.lstrip()) - 2          # the response column, less a little slack
    names, cur = [], []
    for line in lines:
        seg = line[start:].strip() if len(line) > start else ""
        if seg:
            cur.append(seg)
        elif cur:
            names.append(" ".join(cur))
            cur = []
    if cur:
        names.append(" ".join(cur))
    return names


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--src", required=True, type=Path)
    args = ap.parse_args(argv)
    if not shutil.which("pdftotext"):
        raise SystemExit("pdftotext (Poppler) is needed to read the reports")
    bundle = args.src / BUNDLE["file"]
    got = hashlib.sha256(bundle.read_bytes()).hexdigest()
    if got != BUNDLE["sha256"]:
        raise SystemExit(f"{bundle.name}: sha256 {got} is not {BUNDLE['sha256']}")
    reports = {}
    with zipfile.ZipFile(bundle) as zf, tempfile.TemporaryDirectory() as tmp:
        names = {n[: -len(R + ".pdf")] if n.endswith(R + ".pdf") else n[: -len(R + "_v2.pdf")]
                 if n.endswith(R + "_v2.pdf") else n[: -len(R + "_v3.pdf")]: n for n in zf.namelist()}
        for wanted in sorted({r for rs in PROGRAMS.values() for r in rs}):
            member = names[wanted]
            data = zf.read(member)
            path = Path(tmp) / "report.pdf"
            path.write_bytes(data)
            text = subprocess.run(["pdftotext", "-layout", "-l", "15", str(path), "-"], check=True,
                                  capture_output=True, text=True).stdout
            period = re.search(r"A5a\s+Reporting period start date\s+(\S+).*?A5b\s+Reporting period end date\s+(\S+)",
                               text, re.S)
            reports[wanted] = {"file": member, "sha256": hashlib.sha256(data).hexdigest(),
                               "period": [period.group(1), period.group(2)] if period else None,
                               "plans": plan_names(text)}
    def listed(st, rs):
        return sorted({n for r in rs for p in reports[r]["plans"] for n in SAME_AS.get((st, p), [p])})
    programs = [{"state": st, "program_2024": prog, "reports": [reports[r]["file"] for r in rs],
                 "plans": listed(st, rs) if rs else None}
                for (st, prog), rs in sorted(PROGRAMS.items())]
    unused = set(SAME_AS) - {(st, p) for (st, _), rs in PROGRAMS.items() for r in rs for p in reports[r]["plans"]}
    if unused:
        raise SystemExit(f"SAME_AS names no report has: {sorted(unused)}")
    doc = {"about": __doc__.split("\n\n")[0], "bundle": BUNDLE,
           "reports": [reports[k] for k in sorted(reports)], "programs": programs,
           "note": "plans are listed under their 2024 names where the 2025 report names the same plan differently "
                   "(SAME_AS in tools/medicaid_mcpar.py); each report's own names are under reports."}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{OUT.name}: {len(reports)} reports, {sum(1 for p in programs if p['plans'] is not None)} of "
          f"{len(programs)} programs from 2025")
    return 0


if __name__ == "__main__":
    sys.exit(main())
