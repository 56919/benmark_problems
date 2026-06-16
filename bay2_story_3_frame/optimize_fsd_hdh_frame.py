"""
FSD-HDH optimizer for the two-bay three-story frame benchmark.

The script is intentionally a driver around ``main.AbaqusScriptGenerator``:
it does not duplicate the Abaqus modeling/checking logic in the template.

Default workflow:
1. Phase 1: fully stressed design guided fast approach to feasibility.
2. Phase 2: redundancy pruning.
3. Phase 3: perturbation with repair, followed by re-pruning.

The design variables are:
- column_index: one W-section index used by all columns
- beam_index: one W-section index used by all beams

Results are written under F:\\CAE\\benchmark.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from main import AbaqusScriptGenerator


CASE_DIR = Path(__file__).resolve().parent
DEFAULT_ROOT_DIR = Path(r"F:\CAE\benchmark2")
DEFAULT_SECTION_CSV = CASE_DIR / "abaqus_I_profile_data.csv"
DEFAULT_TEMPLATE = CASE_DIR / "abaqus_template.jinja2"
CACHE_SCHEMA_VERSION = 4
REQUIRED_MEMBER_RESULT_COLUMNS = ("Worst_InteractionRatio", "DeflectionRatio", "MassSource")

STEEL_DENSITY_KG_PER_MM3 = 7.85e-6

GROUPS = ("COLUMN", "BEAM")

# Fixed geometry of this benchmark. These are used only for estimating
# potential mass changes before a candidate is actually evaluated.
DEFAULT_GROUP_LENGTH_MM = {
    "COLUMN": 9.0 * 3048.0,
    "BEAM": 6.0 * 10972.8,
}


@dataclass(frozen=True)
class FsdHdhParameters:
    """Hyperparameters controlling the deterministic FSD-HDH search."""

    phase1_gain: float = 1.0
    phase1_growth_cap: Optional[float] = 2.5
    phase1_safe_eta: float = 0.98
    phase1_descent_from_feasible: bool = True
    prune_threshold: float = 0.90
    prune_post_eta_limit: float = 1.00
    prune_step: int = 1
    perturb_step: int = 1
    repair_gain: float = 1.0
    repair_cost_ratio: float = 1.0
    require_redistribution: bool = True
    redistribution_tolerance: float = 1.0e-6
    column_designation_prefix: Optional[str] = "W10"
    beam_designation_prefix: Optional[str] = None
    objective_mass_source: str = "nominal"

    def __post_init__(self) -> None:
        if self.phase1_gain <= 0.0:
            raise ValueError("phase1_gain / xi must be positive.")
        if self.repair_gain <= 0.0:
            raise ValueError("repair_gain must be positive.")
        if self.phase1_growth_cap is not None and self.phase1_growth_cap <= 1.0:
            raise ValueError("phase1_growth_cap must be greater than 1.0.")
        if not 0.0 < self.prune_threshold <= 1.0:
            raise ValueError("prune_threshold / Tprune must be in (0, 1].")
        if not 0.0 < self.prune_post_eta_limit <= 1.0:
            raise ValueError("prune_post_eta_limit must be in (0, 1].")
        if not 0.0 < self.phase1_safe_eta <= 1.0:
            raise ValueError("phase1_safe_eta must be in (0, 1].")
        if self.prune_step < 1 or self.perturb_step < 1:
            raise ValueError("prune_step and perturb_step must be positive integers.")
        if self.repair_cost_ratio <= 0.0:
            raise ValueError("repair_cost_ratio must be positive.")
        if self.redistribution_tolerance < 0.0:
            raise ValueError("redistribution_tolerance must be non-negative.")
        if self.objective_mass_source not in ("nominal", "geometry"):
            raise ValueError("objective_mass_source must be 'nominal' or 'geometry'.")


@dataclass(frozen=True)
class Section:
    index: int
    name: str
    d_mm: float
    tw_mm: float
    bf_mm: float
    tf_mm: float
    area_mm2: float
    ix_mm4: float
    sx_mm3: float
    mass_per_mm: float
    nominal_mass_per_mm: float
    mass_rank: int = -1


@dataclass(frozen=True)
class Design:
    column_index: int
    beam_index: int

    def key(self) -> str:
        return f"{self.column_index}_{self.beam_index}"

    def as_tuple(self) -> Tuple[int, int]:
        return self.column_index, self.beam_index


@dataclass
class GroupResponse:
    group: str
    stress_ratio: float
    deflection_ratio: float
    overall_ratio: float
    controlling_member: Optional[str] = None

    @property
    def eta(self) -> float:
        return max(self.stress_ratio, self.deflection_ratio, self.overall_ratio)


@dataclass
class Evaluation:
    design: Design
    feasible: bool
    analysis_ok: bool
    total_mass_kg: float
    total_weight_n: float
    max_ratio: float
    status: str
    work_dir: str
    member_csv: str
    summary_csv: str
    groups: Dict[str, GroupResponse]
    timestamp: float


class SectionLibrary:
    def __init__(self, csv_path: Path):
        self.csv_path = csv_path
        self.sections: Dict[int, Section] = {}
        self.by_mass: List[Section] = []
        self._load()

    def _load(self) -> None:
        with self.csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            raw_sections: List[Section] = []
            for row in reader:
                index = int(row["Index"])
                name = row["Designation"].strip()
                d = float(row["d"]) * 25.4
                tw = float(row["tw"]) * 25.4
                bf = float(row["bf"]) * 25.4
                tf = float(row["tf"]) * 25.4
                area, ix, sx = self._geometry_properties(d, tw, bf, tf)
                nominal_mass = self._nominal_mass_per_mm(name)
                geometry_mass = area * STEEL_DENSITY_KG_PER_MM3
                raw_sections.append(
                    Section(
                        index=index,
                        name=name,
                        d_mm=d,
                        tw_mm=tw,
                        bf_mm=bf,
                        tf_mm=tf,
                        area_mm2=area,
                        ix_mm4=ix,
                        sx_mm3=sx,
                        mass_per_mm=geometry_mass,
                        nominal_mass_per_mm=nominal_mass or geometry_mass,
                    )
                )

        raw_sections.sort(key=lambda s: (s.mass_per_mm, s.index))
        ranked: List[Section] = []
        for rank, sec in enumerate(raw_sections):
            ranked_sec = Section(**{**asdict(sec), "mass_rank": rank})
            ranked.append(ranked_sec)
            self.sections[ranked_sec.index] = ranked_sec
        self.by_mass = ranked

    @staticmethod
    def _geometry_properties(
        d: float, tw: float, bf: float, tf: float
    ) -> Tuple[float, float, float]:
        h_web = d - 2.0 * tf
        area = 2.0 * bf * tf + h_web * tw
        ix = (
            2.0
            * (bf * tf**3 / 12.0 + bf * tf * (d / 2.0 - tf / 2.0) ** 2)
            + tw * h_web**3 / 12.0
        )
        sx = ix / (d / 2.0)
        return area, ix, sx

    @staticmethod
    def _nominal_mass_per_mm(name: str) -> Optional[float]:
        match = re.search(r"x\s*([0-9]+(?:\.[0-9]+)?)", name, re.IGNORECASE)
        if not match:
            return None
        lb_per_ft = float(match.group(1))
        return lb_per_ft * 0.45359237 / 304.8

    def get(self, index: int) -> Section:
        return self.sections[index]

    def lightest(self) -> Section:
        return self.by_mass[0]

    def heaviest(self) -> Section:
        return self.by_mass[-1]

    def next_lighter(self, index: int) -> Optional[Section]:
        rank = self.get(index).mass_rank
        if rank <= 0:
            return None
        return self.by_mass[rank - 1]

    def step_lighter(self, index: int, steps: int = 1) -> Optional[Section]:
        rank = self.get(index).mass_rank
        target = rank - max(1, steps)
        if target < 0:
            return None
        return self.by_mass[target]

    def step_heavier(self, index: int, steps: int = 1) -> Optional[Section]:
        rank = self.get(index).mass_rank
        target = rank + max(1, steps)
        if target >= len(self.by_mass):
            return None
        return self.by_mass[target]

    def sections_lighter_than(self, index: int) -> List[Section]:
        rank = self.get(index).mass_rank
        return list(reversed(self.by_mass[:rank]))

    def select_by_requirements(
        self,
        area_req: float,
        sx_req: float,
        ix_req: float,
        min_mass_rank: Optional[int] = None,
    ) -> Section:
        for sec in self.by_mass:
            if min_mass_rank is not None and sec.mass_rank < min_mass_rank:
                continue
            if (
                sec.area_mm2 >= area_req
                and sec.sx_mm3 >= sx_req
                and sec.ix_mm4 >= ix_req
            ):
                return sec
        return self.heaviest()

    def select_lighter_by_requirements(
        self,
        current: Section,
        area_req: float,
        sx_req: float,
        ix_req: float,
    ) -> Section:
        chosen = current
        for sec in self.by_mass[: current.mass_rank]:
            if (
                sec.area_mm2 >= area_req
                and sec.sx_mm3 >= sx_req
                and sec.ix_mm4 >= ix_req
            ):
                chosen = sec
                break
        return chosen


class FsdHdhOptimizer:
    def __init__(
        self,
        root_dir: Path = DEFAULT_ROOT_DIR,
        section_csv: Path = DEFAULT_SECTION_CSV,
        template_file: Path = DEFAULT_TEMPLATE,
        reuse_existing: bool = True,
        parameters: Optional[FsdHdhParameters] = None,
        allow_legacy_results: bool = False,
        log_cache_hits: bool = True,
        history_filename: str = "optimization_history.csv",
        cache_filename: str = "optimization_cache.json",
    ):
        self.root_dir = root_dir
        self.section_csv = section_csv
        self.template_file = template_file
        self.reuse_existing = reuse_existing
        self.parameters = parameters or FsdHdhParameters()
        self.allow_legacy_results = allow_legacy_results
        self.log_cache_hits = log_cache_hits
        self.sections = SectionLibrary(section_csv)
        self.group_sections = {
            group: self._build_group_sections(group)
            for group in GROUPS
        }
        self.group_rank = {
            group: {sec.index: rank for rank, sec in enumerate(sections)}
            for group, sections in self.group_sections.items()
        }

        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.history_path = self.root_dir / history_filename
        self.cache_path = self.root_dir / cache_filename

        self.cache: Dict[str, Evaluation] = {}
        self.tabu: set[str] = set()
        self.best_feasible: Optional[Evaluation] = None
        self._load_cache()

    def _build_group_sections(self, group: str) -> List[Section]:
        prefix = self.parameters.column_designation_prefix if group == "COLUMN" else self.parameters.beam_designation_prefix
        sections = [
            sec for sec in self.sections.sections.values()
            if self._matches_prefix(sec, prefix)
        ]
        if not sections:
            raise ValueError(f"No sections available for {group} with prefix={prefix!r}.")
        sections.sort(key=lambda sec: (self._section_mass_per_mm(sec), sec.index))
        return sections

    @staticmethod
    def _matches_prefix(sec: Section, prefix: Optional[str]) -> bool:
        if prefix is None or str(prefix).strip() == "":
            return True
        return sec.name.upper().startswith(str(prefix).strip().upper())

    def _section_mass_per_mm(self, sec: Section) -> float:
        if self.parameters.objective_mass_source == "nominal":
            return sec.nominal_mass_per_mm
        return sec.mass_per_mm

    def _design_allowed(self, design: Design) -> bool:
        return (
            design.column_index in self.group_rank["COLUMN"]
            and design.beam_index in self.group_rank["BEAM"]
        )

    def _load_cache(self) -> None:
        if not self.cache_path.exists():
            return
        try:
            with self.cache_path.open("r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            return

        schema_version = int(raw.get("schema_version", 1))
        if schema_version != CACHE_SCHEMA_VERSION and not self.allow_legacy_results:
            return

        for key, item in raw.get("evaluations", {}).items():
            groups = {
                g: GroupResponse(**data)
                for g, data in item.get("groups", {}).items()
            }
            ev = Evaluation(
                design=Design(**item["design"]),
                feasible=bool(item["feasible"]),
                analysis_ok=bool(item["analysis_ok"]),
                total_mass_kg=float(item["total_mass_kg"]),
                total_weight_n=float(item["total_weight_n"]),
                max_ratio=float(item["max_ratio"]),
                status=str(item["status"]),
                work_dir=str(item["work_dir"]),
                member_csv=str(item["member_csv"]),
                summary_csv=str(item["summary_csv"]),
                groups=groups,
                timestamp=float(item["timestamp"]),
            )
            if not self._design_allowed(ev.design):
                continue
            self.cache[key] = ev
            if ev.analysis_ok:
                self.tabu.add(key)
            self._consider_best(ev)

    def _save_cache(self) -> None:
        payload = {
            "schema_version": CACHE_SCHEMA_VERSION,
            "evaluations": {},
        }
        for key, ev in self.cache.items():
            data = asdict(ev)
            data["design"] = asdict(ev.design)
            data["groups"] = {g: asdict(r) for g, r in ev.groups.items()}
            payload["evaluations"][key] = data
        with self.cache_path.open("w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)

    def _append_history(self, phase: str, ev: Evaluation, note: str = "") -> None:
        first_write = not self.history_path.exists()
        with self.history_path.open("a", encoding="utf-8", newline="") as f:
            fieldnames = [
                "time",
                "phase",
                "column_index",
                "beam_index",
                "column_profile",
                "beam_profile",
                "feasible",
                "analysis_ok",
                "status",
                "total_mass_kg",
                "total_weight_n",
                "max_ratio",
                "column_eta",
                "column_stress_ratio",
                "column_deflection_ratio",
                "beam_eta",
                "beam_stress_ratio",
                "beam_deflection_ratio",
                "work_dir",
                "note",
            ]
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            if first_write:
                writer.writeheader()
            col = self.sections.get(ev.design.column_index)
            beam = self.sections.get(ev.design.beam_index)
            col_resp = ev.groups.get("COLUMN", GroupResponse("COLUMN", 0, 0, 0))
            beam_resp = ev.groups.get("BEAM", GroupResponse("BEAM", 0, 0, 0))
            writer.writerow(
                {
                    "time": time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(ev.timestamp)
                    ),
                    "phase": phase,
                    "column_index": ev.design.column_index,
                    "beam_index": ev.design.beam_index,
                    "column_profile": col.name,
                    "beam_profile": beam.name,
                    "feasible": ev.feasible,
                    "analysis_ok": ev.analysis_ok,
                    "status": ev.status,
                    "total_mass_kg": f"{ev.total_mass_kg:.6f}",
                    "total_weight_n": f"{ev.total_weight_n:.6f}",
                    "max_ratio": f"{ev.max_ratio:.6f}",
                    "column_eta": f"{col_resp.eta:.6f}",
                    "column_stress_ratio": f"{col_resp.stress_ratio:.6f}",
                    "column_deflection_ratio": f"{col_resp.deflection_ratio:.6f}",
                    "beam_eta": f"{beam_resp.eta:.6f}",
                    "beam_stress_ratio": f"{beam_resp.stress_ratio:.6f}",
                    "beam_deflection_ratio": f"{beam_resp.deflection_ratio:.6f}",
                    "work_dir": ev.work_dir,
                    "note": note,
                }
            )

    def evaluate(self, design: Design, phase: str, note: str = "") -> Evaluation:
        key = design.key()
        work_dir = self.root_dir / f"frame_{design.column_index}_{design.beam_index}"
        member_csv = work_dir / "member_strength_results.csv"
        summary_csv = work_dir / "strength_summary.csv"

        if not self._design_allowed(design):
            raise ValueError(
                f"Design {design.key()} is outside the allowed section filters."
            )

        if self.reuse_existing and key in self.cache and self.cache[key].analysis_ok:
            ev = replace(self.cache[key], timestamp=time.time())
            if self.log_cache_hits:
                self._append_history(phase, ev, self._merge_note(note, "cache_hit=true"))
            return ev

        if self.reuse_existing and self._can_reuse_member_csv(member_csv):
            ev = self._parse_evaluation(design, work_dir)
        else:
            generator = AbaqusScriptGenerator(
                beam_index=design.beam_index,
                column_index=design.column_index,
                root_dir=str(self.root_dir),
                csv_file=str(self.section_csv),
                template_file=str(self.template_file),
            )
            script_path = generator.generate_script()
            if script_path is None:
                ev = self._failed_evaluation(design, work_dir)
            else:
                generator.run_abaqus_job()
                ev = self._parse_evaluation(design, work_dir)

        self.cache[key] = ev
        if ev.analysis_ok:
            self.tabu.add(key)
        self._consider_best(ev)
        self._append_history(phase, ev, note)
        self._save_cache()
        return ev

    def _merge_note(self, *parts: str) -> str:
        return ";".join(part for part in parts if part)

    def _can_reuse_member_csv(self, member_csv: Path) -> bool:
        if not member_csv.exists():
            return False
        if self.allow_legacy_results:
            return True
        try:
            with member_csv.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.reader(f)
                header = next(reader, [])
        except Exception:
            return False
        columns = {name.strip() for name in header}
        return all(col in columns for col in REQUIRED_MEMBER_RESULT_COLUMNS)

    def _failed_evaluation(self, design: Design, work_dir: Path) -> Evaluation:
        return Evaluation(
            design=design,
            feasible=False,
            analysis_ok=False,
            total_mass_kg=math.inf,
            total_weight_n=math.inf,
            max_ratio=math.inf,
            status="ANALYSIS_FAILED",
            work_dir=str(work_dir),
            member_csv=str(work_dir / "member_strength_results.csv"),
            summary_csv=str(work_dir / "strength_summary.csv"),
            groups={},
            timestamp=time.time(),
        )

    def _parse_evaluation(self, design: Design, work_dir: Path) -> Evaluation:
        member_csv = work_dir / "member_strength_results.csv"
        summary_csv = work_dir / "strength_summary.csv"
        if not member_csv.exists():
            return self._failed_evaluation(design, work_dir)

        with member_csv.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))

        if not rows:
            return self._failed_evaluation(design, work_dir)

        groups = self._parse_group_responses(rows)
        feasible = all(str(row.get("Status", "")).upper() == "OK" for row in rows)
        total_mass = self._first_float(rows[0], ["Total_Steel_Mass_kg"])
        total_weight = self._first_float(rows[0], ["Total_Steel_Weight_N"])
        if total_mass <= 0.0:
            total_mass = sum(self._float(row.get("Mass_kg")) for row in rows)
        if total_weight <= 0.0:
            total_weight = sum(self._float(row.get("Weight_N")) for row in rows)

        max_ratio = 0.0
        for row in rows:
            max_ratio = max(max_ratio, self._row_overall_ratio(row))
        status = "OK" if feasible else "NG"

        # Prefer summary status if present, but keep member CSV as the source
        # of truth because it is what the algorithm consumes.
        if summary_csv.exists():
            try:
                with summary_csv.open("r", encoding="utf-8-sig", newline="") as f:
                    summary_rows = list(csv.DictReader(f))
                if summary_rows:
                    status = summary_rows[0].get("Status", status) or status
                    total_mass = self._float(
                        summary_rows[0].get("Total_Steel_Mass_kg"),
                        total_mass,
                    )
                    total_weight = self._float(
                        summary_rows[0].get("Total_Steel_Weight_N"),
                        total_weight,
                    )
            except Exception:
                pass

        return Evaluation(
            design=design,
            feasible=feasible,
            analysis_ok=True,
            total_mass_kg=total_mass,
            total_weight_n=total_weight,
            max_ratio=max_ratio,
            status=status,
            work_dir=str(work_dir),
            member_csv=str(member_csv),
            summary_csv=str(summary_csv),
            groups=groups,
            timestamp=time.time(),
        )

    def _parse_group_responses(
        self, rows: List[Dict[str, str]]
    ) -> Dict[str, GroupResponse]:
        result: Dict[str, GroupResponse] = {}
        for group in GROUPS:
            group_rows = [
                row
                for row in rows
                if str(row.get("Member_Type", "")).strip().upper() == group
            ]
            stress = 0.0
            deflection = 0.0
            overall = 0.0
            controlling_member = None
            for row in group_rows:
                s = self._row_stress_ratio(row)
                d = self._row_deflection_ratio(row)
                o = self._row_overall_ratio(row)
                eta = max(s, d, o)
                if eta > max(stress, deflection, overall):
                    controlling_member = row.get("Member_ID")
                stress = max(stress, s)
                deflection = max(deflection, d)
                overall = max(overall, o)
            result[group] = GroupResponse(
                group=group,
                stress_ratio=stress,
                deflection_ratio=deflection,
                overall_ratio=overall,
                controlling_member=controlling_member,
            )
        return result

    def _row_stress_ratio(self, row: Dict[str, str]) -> float:
        explicit = self._first_float(
            row,
            [
                "StressRatio",
                "MaxStressRatio",
                "Worst_StressRatio",
                "StrengthRatio",
                "Strength_Utilization",
                "SigmaRatio",
                "Sigma_Utilization",
            ],
        )
        if explicit > 0.0:
            return explicit

        for key, value in row.items():
            low = key.lower()
            if ("stress" in low or "sigma" in low or "strength" in low) and (
                "ratio" in low or "utilization" in low
            ):
                explicit = max(explicit, self._float(value))
        if explicit > 0.0:
            return explicit

        # For the current AISC-H1 template, interaction ratio is the stress-like
        # component-level constraint. Treat it as strength utilization.
        return self._first_float(
            row,
            ["Worst_InteractionRatio", "InteractionRatio", "Ratio"],
        )

    def _row_deflection_ratio(self, row: Dict[str, str]) -> float:
        explicit = self._first_float(
            row,
            [
                "DeflectionRatio",
                "MaxDeflectionRatio",
                "Worst_DeflectionRatio",
                "Deflection_Utilization",
                "DisplacementRatio",
                "MaxDisplacementRatio",
                "StiffnessRatio",
                "Stiffness_Utilization",
            ],
        )
        for key, value in row.items():
            low = key.lower()
            if (
                "deflect" in low
                or "displacement" in low
                or "stiffness" in low
                or low in ("delta_ratio", "dratio")
            ) and ("ratio" in low or "utilization" in low):
                explicit = max(explicit, self._float(value))
        return explicit

    def _row_overall_ratio(self, row: Dict[str, str]) -> float:
        ratio = max(
            self._first_float(
                row,
                [
                    "Worst_InteractionRatio",
                    "InteractionRatio",
                    "UtilizationRatio",
                    "MaxUtilizationRatio",
                    "Ratio",
                ],
            ),
            self._row_stress_ratio(row),
            self._row_deflection_ratio(row),
        )
        if ratio <= 0.0 and str(row.get("Status", "")).strip().upper() != "OK":
            ratio = 1.01
        return ratio

    @staticmethod
    def _float(value: object, default: float = 0.0) -> float:
        try:
            if value is None:
                return default
            text = str(value).strip()
            if not text or text.upper() == "NA":
                return default
            return float(text)
        except Exception:
            return default

    def _first_float(self, row: Dict[str, str], keys: Iterable[str]) -> float:
        for key in keys:
            if key in row:
                value = self._float(row.get(key))
                if value > 0.0:
                    return value
        return 0.0

    def _consider_best(self, ev: Evaluation) -> None:
        if not ev.analysis_ok or not ev.feasible:
            return
        if self.best_feasible is None or ev.total_mass_kg < self.best_feasible.total_mass_kg:
            self.best_feasible = ev

    def phase1_guided_update(self, ev: Evaluation, gain: Optional[float] = None) -> Design:
        if gain is None:
            gain = self.parameters.phase1_gain
        column = self.sections.get(ev.design.column_index)
        beam = self.sections.get(ev.design.beam_index)

        next_col = self._guided_section_for_group("COLUMN", column, ev, gain)
        next_beam = self._guided_section_for_group("BEAM", beam, ev, gain)

        return Design(column_index=next_col.index, beam_index=next_beam.index)

    def _guided_section_for_group(
        self, group: str, current: Section, ev: Evaluation, gain: float
    ) -> Section:
        resp = ev.groups.get(group)
        if resp is None or resp.eta <= 1.0:
            return current

        stress_factor = self._fsd_growth_factor(
            max(resp.stress_ratio, resp.overall_ratio), gain
        )
        deflection_factor = self._fsd_growth_factor(resp.deflection_ratio, gain)

        area_req = current.area_mm2 * stress_factor
        sx_req = current.sx_mm3 * stress_factor
        ix_req = current.ix_mm4 * deflection_factor

        chosen = self._select_group_by_requirements(
            group=group,
            area_req=area_req,
            sx_req=sx_req,
            ix_req=ix_req,
            min_group_rank=self._group_section_rank(group, current.index),
        )

        # Adjacent W-shapes are not guaranteed to improve A, W and I together.
        # If the envelope target cannot move, pick the nearest heavier section
        # that improves the active deficient properties instead of blindly
        # stepping by index.
        if chosen.index == current.index:
            fallback = self._nearest_envelope_improver(group, current, resp)
            if fallback is not None:
                return fallback
        return chosen

    def _fsd_growth_factor(self, utilization: float, gain: float) -> float:
        if utilization <= 1.0:
            return 1.0
        factor = utilization * gain
        if self.parameters.phase1_growth_cap is not None:
            factor = min(factor, self.parameters.phase1_growth_cap)
        return max(factor, 1.0)

    def _nearest_envelope_improver(
        self, group: str, current: Section, resp: GroupResponse
    ) -> Optional[Section]:
        need_area = max(resp.stress_ratio, resp.overall_ratio) > 1.0
        need_sx = need_area
        need_ix = resp.deflection_ratio > 1.0

        current_rank = self._group_section_rank(group, current.index)
        for sec in self._group_sections(group)[current_rank + 1 :]:
            area_ok = (not need_area) or sec.area_mm2 > current.area_mm2
            sx_ok = (not need_sx) or sec.sx_mm3 > current.sx_mm3
            ix_ok = (not need_ix) or sec.ix_mm4 > current.ix_mm4
            if area_ok and sx_ok and ix_ok:
                return sec
        return self._step_group_heavier(group, current.index)

    def run_phase1(
        self,
        initial: Optional[Design] = None,
        max_iterations: int = 12,
    ) -> Evaluation:
        if initial is None:
            design = Design(
                column_index=self._lightest_group_section("COLUMN").index,
                beam_index=self._lightest_group_section("BEAM").index,
            )
        else:
            design = initial
            if not self._design_allowed(design):
                raise ValueError(
                    f"Initial design {design.key()} is outside the allowed section filters."
                )

        feasible_initial_descent = (
            initial is not None and self.parameters.phase1_descent_from_feasible
        )
        last_ev: Optional[Evaluation] = None
        for iteration in range(1, max_iterations + 1):
            ev = self.evaluate(
                design,
                "phase1",
                f"iteration={iteration};xi={self.parameters.phase1_gain:.6f}",
            )
            last_ev = ev
            if ev.analysis_ok and ev.feasible:
                if feasible_initial_descent and iteration == 1:
                    return self._phase1_feasible_descent(
                        ev,
                        start_iteration=iteration,
                        max_iterations=max_iterations,
                    )
                return ev

            guided = self.phase1_guided_update(ev)
            if guided == design:
                # Approximation stalled. Move the currently most violated group
                # one rank upward to keep the feasible-region search alive.
                guided = self._force_one_step_upgrade(design, ev)
            if guided == design:
                return ev
            design = guided

        assert last_ev is not None
        return last_ev

    def _phase1_feasible_descent(
        self,
        start: Evaluation,
        start_iteration: int,
        max_iterations: int,
    ) -> Evaluation:
        current = start
        if self._max_group_eta(current) >= self.parameters.phase1_safe_eta:
            return current

        for iteration in range(start_iteration + 1, max_iterations + 1):
            candidate = self._phase1_downgrade_update(current)
            if candidate == current.design:
                return current

            ev = self.evaluate(
                candidate,
                "phase1_descent",
                (
                    f"iteration={iteration};from_feasible=true;"
                    f"xi={self.parameters.phase1_gain:.6f}"
                ),
            )
            if not ev.analysis_ok or not ev.feasible:
                return current
            current = ev
            if self._max_group_eta(current) >= self.parameters.phase1_safe_eta:
                return current
        return current

    def _phase1_downgrade_update(self, ev: Evaluation) -> Design:
        gain = max(self.parameters.phase1_gain, 1.0e-9)
        column = self.sections.get(ev.design.column_index)
        beam = self.sections.get(ev.design.beam_index)
        next_col = self._downgrade_section_for_group("COLUMN", column, ev, gain)
        next_beam = self._downgrade_section_for_group("BEAM", beam, ev, gain)
        return Design(column_index=next_col.index, beam_index=next_beam.index)

    def _downgrade_section_for_group(
        self, group: str, current: Section, ev: Evaluation, gain: float
    ) -> Section:
        resp = ev.groups.get(group)
        if resp is None:
            return current

        stress_factor = max(resp.stress_ratio, resp.overall_ratio, 0.0) / gain
        deflection_factor = max(resp.deflection_ratio, 0.0) / gain
        if max(stress_factor, deflection_factor) >= self.parameters.phase1_safe_eta:
            return current

        area_req = current.area_mm2 * stress_factor
        sx_req = current.sx_mm3 * stress_factor
        ix_req = current.ix_mm4 * deflection_factor
        return self._select_group_lighter_by_requirements(
            group=group,
            current=current,
            area_req=area_req,
            sx_req=sx_req,
            ix_req=ix_req,
        )

    def _max_group_eta(self, ev: Evaluation) -> float:
        if not ev.groups:
            return math.inf
        return max(resp.eta for resp in ev.groups.values())

    def _force_one_step_upgrade(self, design: Design, ev: Evaluation) -> Design:
        col_eta = ev.groups.get("COLUMN", GroupResponse("COLUMN", 0, 0, 0)).eta
        beam_eta = ev.groups.get("BEAM", GroupResponse("BEAM", 0, 0, 0)).eta
        col = self.sections.get(design.column_index)
        beam = self.sections.get(design.beam_index)

        if col_eta >= beam_eta and self._step_group_heavier("COLUMN", col.index) is not None:
            next_col = self._nearest_envelope_improver(
                "COLUMN",
                col,
                ev.groups.get("COLUMN", GroupResponse("COLUMN", 0, 0, col_eta)),
            )
            if next_col is None:
                next_col = self._step_group_heavier("COLUMN", col.index)
            if next_col is None:
                return design
            return Design(
                column_index=next_col.index,
                beam_index=design.beam_index,
            )
        if self._step_group_heavier("BEAM", beam.index) is not None:
            next_beam = self._nearest_envelope_improver(
                "BEAM",
                beam,
                ev.groups.get("BEAM", GroupResponse("BEAM", 0, 0, beam_eta)),
            )
            if next_beam is None:
                next_beam = self._step_group_heavier("BEAM", beam.index)
            if next_beam is None:
                return design
            return Design(
                column_index=design.column_index,
                beam_index=next_beam.index,
            )
        return design

    def run_phase2_pruning(
        self,
        start: Evaluation,
        max_iterations: int = 100,
    ) -> Evaluation:
        current = start
        if not current.feasible:
            return current

        for iteration in range(1, max_iterations + 1):
            candidate = self._prune_candidate(current)
            if candidate is None:
                return current
            saving, design, note = candidate
            ev = self.evaluate(
                design,
                "phase2",
                f"iteration={iteration};saving_est={saving:.6f};{note}",
            )
            if (
                ev.analysis_ok
                and ev.feasible
                and ev.total_mass_kg < current.total_mass_kg
            ):
                current = ev
                continue
            return current
        return current

    def _prune_candidate(self, ev: Evaluation) -> Optional[Tuple[float, Design, str]]:
        group = self._least_utilized_prunable_group(ev)
        if group is None:
            return None

        current_sec = self._group_section(ev.design, group)
        lighter = self._step_group_lighter(
            group,
            current_sec.index, steps=self.parameters.prune_step
        )
        if lighter is None:
            return None

        if group == "COLUMN":
            candidate = Design(column_index=lighter.index, beam_index=ev.design.beam_index)
        else:
            candidate = Design(column_index=ev.design.column_index, beam_index=lighter.index)

        saving = self._group_mass(group, current_sec) - self._group_mass(group, lighter)
        note = (
            f"downgrade={group};eta={ev.groups[group].eta:.6f};"
            f"t_prune={self.parameters.prune_threshold:.6f};"
            f"accept_eta_limit=1.000000;"
            f"step={self.parameters.prune_step}"
        )
        return saving, candidate, note

    def _least_utilized_prunable_group(self, ev: Evaluation) -> Optional[str]:
        candidates: List[Tuple[float, str]] = []
        for group in GROUPS:
            sec = self._group_section(ev.design, group)
            if self._group_section_rank(group, sec.index) <= 0:
                continue
            resp = ev.groups.get(group)
            if resp is None:
                continue
            if resp.eta <= self.parameters.prune_threshold:
                candidates.append((resp.eta, group))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], self._group_mass(item[1], self._group_section(ev.design, item[1]))))
        return candidates[0][1]

    def run_phase3_perturb_repair(
        self,
        start: Evaluation,
        max_outer_iterations: int = 20,
        max_repair_steps: int = 12,
    ) -> Evaluation:
        current = start
        if not current.feasible:
            return current

        for outer in range(1, max_outer_iterations + 1):
            perturbations = self._one_step_perturbations(current.design)
            improved = False
            for saving, perturbed, source in perturbations:
                result = self._repair_path(
                    base=current,
                    perturbed=perturbed,
                    source=source,
                    saving=saving,
                    max_steps=max_repair_steps,
                    outer=outer,
                )
                if result is None:
                    continue
                if result.total_mass_kg < current.total_mass_kg:
                    current = self.run_phase2_pruning(result)
                    improved = True
                    break
            if not improved:
                return current
        return current

    def _one_step_perturbations(self, design: Design) -> List[Tuple[float, Design, str]]:
        col = self.sections.get(design.column_index)
        beam = self.sections.get(design.beam_index)
        items: List[Tuple[float, Design, str]] = []

        lighter_col = self._step_group_lighter(
            "COLUMN",
            col.index, steps=self.parameters.perturb_step
        )
        if lighter_col is not None:
            cand = Design(column_index=lighter_col.index, beam_index=design.beam_index)
            saving = self._group_mass("COLUMN", col) - self._group_mass("COLUMN", lighter_col)
            items.append((saving, cand, "COLUMN"))

        lighter_beam = self._step_group_lighter(
            "BEAM",
            beam.index, steps=self.parameters.perturb_step
        )
        if lighter_beam is not None:
            cand = Design(column_index=design.column_index, beam_index=lighter_beam.index)
            saving = self._group_mass("BEAM", beam) - self._group_mass("BEAM", lighter_beam)
            items.append((saving, cand, "BEAM"))

        items.sort(key=lambda x: x[0], reverse=True)
        return items

    def _repair_path(
        self,
        base: Evaluation,
        perturbed: Design,
        source: str,
        saving: float,
        max_steps: int,
        outer: int,
    ) -> Optional[Evaluation]:
        ev = self.evaluate(
            perturbed,
            "phase3_perturb",
            f"outer={outer};source={source};saving={saving:.6f}",
        )
        if ev.analysis_ok and ev.feasible:
            if base.total_mass_kg - ev.total_mass_kg > 0.0:
                return ev
            return None

        if self.parameters.require_redistribution and not self._violation_shifted(
            ev, source
        ):
            return None

        current = ev
        for step in range(1, max_steps + 1):
            repaired = self.phase1_guided_update(
                current, gain=self.parameters.repair_gain
            )
            if repaired == current.design:
                return None

            added_cost = self._estimated_design_mass(repaired) - self._estimated_design_mass(perturbed)
            if added_cost >= saving * self.parameters.repair_cost_ratio:
                return None

            current = self.evaluate(
                repaired,
                "phase3_repair",
                (
                    f"outer={outer};step={step};source={source};"
                    f"saving={saving:.6f};added_cost_est={added_cost:.6f};"
                    f"repair_gain={self.parameters.repair_gain:.6f}"
                ),
            )
            if current.analysis_ok and current.feasible:
                net_gain = base.total_mass_kg - current.total_mass_kg
                if net_gain > 0.0:
                    return current
                return None

        return None

    def _violation_shifted(self, ev: Evaluation, source: str) -> bool:
        violated = {
            group
            for group, resp in ev.groups.items()
            if resp.eta > 1.0 + self.parameters.redistribution_tolerance
        }
        if not violated:
            return True
        return any(group != source for group in violated)

    def _group_mass(self, group: str, sec: Section) -> float:
        return self._section_mass_per_mm(sec) * DEFAULT_GROUP_LENGTH_MM[group]

    def _group_sections(self, group: str) -> List[Section]:
        return self.group_sections[group]

    def _group_section_rank(self, group: str, index: int) -> int:
        if index not in self.group_rank[group]:
            raise ValueError(
                f"Section index {index} is not allowed for {group} under the current section filter."
            )
        return self.group_rank[group][index]

    def _lightest_group_section(self, group: str) -> Section:
        return self._group_sections(group)[0]

    def _step_group_lighter(
        self, group: str, index: int, steps: int = 1
    ) -> Optional[Section]:
        rank = self._group_section_rank(group, index)
        target = rank - max(1, steps)
        if target < 0:
            return None
        return self._group_sections(group)[target]

    def _step_group_heavier(
        self, group: str, index: int, steps: int = 1
    ) -> Optional[Section]:
        rank = self._group_section_rank(group, index)
        target = rank + max(1, steps)
        sections = self._group_sections(group)
        if target >= len(sections):
            return None
        return sections[target]

    def _select_group_by_requirements(
        self,
        group: str,
        area_req: float,
        sx_req: float,
        ix_req: float,
        min_group_rank: Optional[int] = None,
    ) -> Section:
        sections = self._group_sections(group)
        for rank, sec in enumerate(sections):
            if min_group_rank is not None and rank < min_group_rank:
                continue
            if (
                sec.area_mm2 >= area_req
                and sec.sx_mm3 >= sx_req
                and sec.ix_mm4 >= ix_req
            ):
                return sec
        return sections[-1]

    def _select_group_lighter_by_requirements(
        self,
        group: str,
        current: Section,
        area_req: float,
        sx_req: float,
        ix_req: float,
    ) -> Section:
        chosen = current
        rank = self._group_section_rank(group, current.index)
        for sec in self._group_sections(group)[:rank]:
            if (
                sec.area_mm2 >= area_req
                and sec.sx_mm3 >= sx_req
                and sec.ix_mm4 >= ix_req
            ):
                chosen = sec
                break
        return chosen

    def _group_section(self, design: Design, group: str) -> Section:
        if group == "COLUMN":
            return self.sections.get(design.column_index)
        if group == "BEAM":
            return self.sections.get(design.beam_index)
        raise ValueError(f"Unknown group: {group}")

    def _estimated_design_mass(self, design: Design) -> float:
        return self._group_mass("COLUMN", self.sections.get(design.column_index)) + self._group_mass(
            "BEAM", self.sections.get(design.beam_index)
        )

    def optional_exhaustive_verify_below_best(self) -> Optional[Evaluation]:
        """Expensive proof-oriented check for this two-variable benchmark.

        It evaluates every pair whose estimated mass is below the current best.
        Use only when you want a deterministic global check and can afford many
        Abaqus runs.
        """
        if self.best_feasible is None:
            return None

        best = self.best_feasible
        for col in self._group_sections("COLUMN"):
            for beam in self._group_sections("BEAM"):
                design = Design(column_index=col.index, beam_index=beam.index)
                if design.key() in self.tabu:
                    continue
                if self._estimated_design_mass(design) >= best.total_mass_kg:
                    continue
                ev = self.evaluate(
                    design,
                    "global_check",
                    "estimated_mass_below_current_best",
                )
                if ev.feasible and ev.total_mass_kg < best.total_mass_kg:
                    best = ev
        return best

    def run(
        self,
        initial: Optional[Design] = None,
        phase1_max: int = 12,
        prune_max: int = 100,
        perturb_max: int = 20,
        repair_max: int = 12,
        global_check: bool = False,
    ) -> Evaluation:
        phase1 = self.run_phase1(initial=initial, max_iterations=phase1_max)
        if not phase1.feasible:
            return phase1

        pruned = self.run_phase2_pruning(phase1, max_iterations=prune_max)
        optimized = self.run_phase3_perturb_repair(
            pruned,
            max_outer_iterations=perturb_max,
            max_repair_steps=repair_max,
        )
        final = self.run_phase2_pruning(optimized, max_iterations=prune_max)

        if global_check:
            checked = self.optional_exhaustive_verify_below_best()
            if checked is not None:
                final = checked

        self._write_best_summary(final)
        return final

    def _write_best_summary(self, ev: Evaluation) -> None:
        best_path = self.root_dir / "best_design_summary.csv"
        col = self.sections.get(ev.design.column_index)
        beam = self.sections.get(ev.design.beam_index)
        with best_path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=[
                    "column_index",
                    "column_profile",
                    "beam_index",
                    "beam_profile",
                    "feasible",
                    "status",
                    "total_mass_kg",
                    "total_weight_n",
                    "max_ratio",
                    "work_dir",
                    "member_csv",
                    "summary_csv",
                ],
            )
            writer.writeheader()
            writer.writerow(
                {
                    "column_index": ev.design.column_index,
                    "column_profile": col.name,
                    "beam_index": ev.design.beam_index,
                    "beam_profile": beam.name,
                    "feasible": ev.feasible,
                    "status": ev.status,
                    "total_mass_kg": f"{ev.total_mass_kg:.6f}",
                    "total_weight_n": f"{ev.total_weight_n:.6f}",
                    "max_ratio": f"{ev.max_ratio:.6f}",
                    "work_dir": ev.work_dir,
                    "member_csv": ev.member_csv,
                    "summary_csv": ev.summary_csv,
                }
            )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run FSD-HDH optimization for the frame benchmark."
    )
    parser.add_argument("--root-dir", default=str(DEFAULT_ROOT_DIR))
    parser.add_argument("--section-csv", default=str(DEFAULT_SECTION_CSV))
    parser.add_argument("--template-file", default=str(DEFAULT_TEMPLATE))
    parser.add_argument("--start-column", type=int, default=None)
    parser.add_argument("--start-beam", type=int, default=None)
    parser.add_argument(
        "--column-prefix",
        default="W10",
        help="Restrict column sections by designation prefix. Default W10 matches the reference paper.",
    )
    parser.add_argument(
        "--beam-prefix",
        default=None,
        help="Restrict beam sections by designation prefix. Default keeps the full W-shape beam library.",
    )
    parser.add_argument(
        "--objective-mass-source",
        choices=("nominal", "geometry"),
        default="nominal",
        help="Use nominal W-shape weight or geometric area*density for optimization mass.",
    )
    parser.add_argument("--phase1-max", type=int, default=12)
    parser.add_argument("--prune-max", type=int, default=100)
    parser.add_argument("--perturb-max", type=int, default=20)
    parser.add_argument("--repair-max", type=int, default=12)
    parser.add_argument(
        "--xi",
        type=float,
        default=1.0,
        help="Phase 1 multiplicative FSD envelope gain; larger values upgrade more aggressively.",
    )
    parser.add_argument(
        "--phase1-growth-cap",
        type=float,
        default=2.5,
        help="Maximum single-iteration multiplier for Phase 1 A/Sx/Ix envelope targets.",
    )
    parser.add_argument(
        "--phase1-safe-eta",
        type=float,
        default=0.98,
        help="Stop feasible-start Phase 1 descent once any group eta approaches this value.",
    )
    parser.add_argument(
        "--disable-phase1-descent",
        action="store_true",
        help="Disable the Equation-5-style downgrade when a user-specified initial design is already feasible.",
    )
    parser.add_argument(
        "--t-prune",
        type=float,
        default=0.90,
        help="Phase 2 pruning threshold for the least utilized group.",
    )
    parser.add_argument(
        "--phase2-post-eta-limit",
        type=float,
        default=1.00,
        help="Compatibility option retained for old command lines; Phase 2 accepts downgrades by feasibility, i.e. max eta <= 1.0.",
    )
    parser.add_argument("--prune-step", type=int, default=1)
    parser.add_argument("--perturb-step", type=int, default=1)
    parser.add_argument(
        "--repair-xi",
        type=float,
        default=1.0,
        help="FSD envelope gain used during Phase 3 repair.",
    )
    parser.add_argument(
        "--repair-cost-ratio",
        type=float,
        default=1.0,
        help="Allow repair while added mass is below this ratio times perturbation saving.",
    )
    parser.add_argument(
        "--disable-redistribution-check",
        action="store_true",
        help="Allow Phase 3 repair even if the violation remains on the perturbation source.",
    )
    parser.add_argument(
        "--redistribution-tol",
        type=float,
        default=1.0e-6,
        help="Tolerance for judging whether a group is over the utilization boundary.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ignore existing result folders and rerun analyses.",
    )
    parser.add_argument(
        "--allow-legacy-results",
        action="store_true",
        help="Reuse old strength-only CSV/cache entries that do not contain DeflectionRatio.",
    )
    parser.add_argument(
        "--no-log-cache-hits",
        action="store_true",
        help="Do not append history rows when an evaluation is served from cache.",
    )
    parser.add_argument(
        "--global-check",
        action="store_true",
        help="Expensive: evaluate all lower-estimated-mass pairs to verify the best.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    initial = None
    if args.start_column is not None or args.start_beam is not None:
        if args.start_column is None or args.start_beam is None:
            raise ValueError("--start-column and --start-beam must be set together.")
        initial = Design(column_index=args.start_column, beam_index=args.start_beam)

    parameters = FsdHdhParameters(
        phase1_gain=args.xi,
        phase1_growth_cap=args.phase1_growth_cap,
        phase1_safe_eta=args.phase1_safe_eta,
        phase1_descent_from_feasible=not args.disable_phase1_descent,
        prune_threshold=args.t_prune,
        prune_post_eta_limit=args.phase2_post_eta_limit,
        prune_step=args.prune_step,
        perturb_step=args.perturb_step,
        repair_gain=args.repair_xi,
        repair_cost_ratio=args.repair_cost_ratio,
        require_redistribution=not args.disable_redistribution_check,
        redistribution_tolerance=args.redistribution_tol,
        column_designation_prefix=args.column_prefix,
        beam_designation_prefix=args.beam_prefix,
        objective_mass_source=args.objective_mass_source,
    )

    optimizer = FsdHdhOptimizer(
        root_dir=Path(args.root_dir),
        section_csv=Path(args.section_csv),
        template_file=Path(args.template_file),
        reuse_existing=not args.force,
        parameters=parameters,
        allow_legacy_results=args.allow_legacy_results,
        log_cache_hits=not args.no_log_cache_hits,
    )
    final = optimizer.run(
        initial=initial,
        phase1_max=args.phase1_max,
        prune_max=args.prune_max,
        perturb_max=args.perturb_max,
        repair_max=args.repair_max,
        global_check=args.global_check,
    )

    col = optimizer.sections.get(final.design.column_index)
    beam = optimizer.sections.get(final.design.beam_index)
    print("[Optimization finished]")
    print(f"Column: {final.design.column_index} -> {col.name}")
    print(f"Beam:   {final.design.beam_index} -> {beam.name}")
    print(f"Feasible: {final.feasible} | Status: {final.status}")
    print(f"Total mass: {final.total_mass_kg:.6f} kg")
    print(f"Max ratio:  {final.max_ratio:.6f}")
    print(f"Work dir:   {final.work_dir}")


if __name__ == "__main__":
    main()
