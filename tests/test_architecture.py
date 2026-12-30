"""Keep the shared arithmetic and read-only reports independent of their writers."""

import ast
from importlib.util import resolve_name
from pathlib import Path
from unittest import TestCase


def imports(module):
    source = Path(__file__).resolve().parents[1].joinpath(*module.split(".")).with_suffix(".py")
    package = module.rpartition(".")[0]
    if not source.exists():
        source = source.with_suffix("") / "__init__.py"
        package = module
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            yield base
            yield from (f"{base}.{alias.name}" for alias in node.names)


def dependencies(*roots):
    """Follow project imports, including imports inside functions and package initializers."""
    root = Path(__file__).resolve().parents[1]
    modules = {".".join(path.relative_to(root).with_suffix("").parts).removesuffix(".__init__")
               for path in (root / "src").rglob("*.py")}
    seen = set()
    pending = list(roots)
    while pending:
        module = pending.pop()
        if module in seen or module not in modules:
            continue
        seen.add(module)
        pending.append(module.rpartition(".")[0])
        pending.extend(imports(module))
    return seen


class DependencyBoundaries(TestCase):
    def test_review_calculation_does_not_import_its_report_builder(self):
        self.assertNotIn("src.forecast.daily_reports", dependencies("src.forecast.review"))

    def test_dashboard_and_delivery_readers_never_pull_in_offline_replays(self):
        for root in ("src.workbench", "src.daily", "src.recovery"):
            with self.subTest(root=root):
                reachable = dependencies(root)
                self.assertFalse({"src.modeling.forward_scores", "src.modeling.similar_replay",
                                  "src.modeling.forward_validation", "src.adoption"} & reachable)
                if root == "src.workbench":
                    self.assertNotIn("src.daily", reachable)
                else:
                    self.assertIn("src.modeling.forward_archive", reachable)

    def test_reference_calculation_does_not_depend_on_decision_workflows(self):
        writers = {"src.forecast.candidates", "src.forecast.decisions"}
        for module in ("src.forecast.reference_model", "src.modeling.similar_days", "src.modeling.benchmarks"):
            with self.subTest(module=module):
                self.assertFalse(writers.intersection(imports(module)), "请从 reference_model 复用逐户计算")

    def test_published_report_readers_do_not_depend_on_raw_batch_processing(self):
        writers = {"src.modeling.forward_validation", "src.modeling.forward_scores",
                   "src.modeling.persistence_forward"}
        for module in ("src.modeling.hainan_forward_reports", "src.modeling.forward_reports"):
            with self.subTest(module=module):
                self.assertFalse(writers.intersection(imports(module)), "请通过 forward_reports 读取已发布汇总")

    def test_v4_report_reader_only_reads_published_aggregates(self):
        library = dependencies("src.modeling.hainan_forward_reports")
        forbidden = {module for module in library if module != "src.modeling.hainan_forward_reports" and module.startswith(
            ("src.forecast", "src.modeling.hainan_", "src.modeling.forward_", "src.markets")
        )}
        self.assertFalse(forbidden, f"V4 日报只能读取已发布汇总，不能加载模型、批次或结算实现 {forbidden}")

    def test_production_forecast_has_no_experiment_or_replay_dependencies(self):
        production = dependencies("src.forecast.candidates", "src.forecast.periods", "src.forecast.decisions")
        self.assertIn("src.modeling.similar_base", production)
        forbidden = {m for m in production if m.startswith("src.modeling.") and (
            m.endswith("_replay") or m.startswith(("src.modeling.forward_", "src.modeling.load_ml"))
            or m.startswith("src.modeling.guangdong_portfolio")
            or m.split(".")[-1] in {"similar_days", "similar_revision", "model_choice", "persistence_forward"})}
        self.assertFalse(forbidden, f"正式预测请复用 similar_base，共用计算不能引入试验或留样流程 {forbidden}")

    def test_guangdong_forward_does_not_import_offline_replays(self):
        live = {"src.modeling.load_ml_" + name for name in (
            "forward", "inputs", "sequence", "conditional", "fusion", "heat", "overrun", "zero")}
        imports = dependencies("src.modeling.load_ml_forward")
        self.assertFalse({m for m in imports if m.startswith("src.modeling.load_ml")} - live,
                         "广东前瞻新增了模型依赖，请核实它属于投产计算而非离线试验或报表")

    def test_diagnostics_never_import_candidate_or_forward_writers(self):
        writers = {"src.forecast.candidates", "src.forecast.decisions", "src.modeling.forward_validation",
                   "src.modeling.persistence_forward"}
        self.assertFalse(writers & dependencies("src.modeling.diagnostics"),
                         "诊断只能读取既有版本，请将共用算术移入独立模块")

    def test_shared_workflows_resolve_market_adapters_through_registry(self):
        for module in ("src.workbench", "src.update_data", "src.forecast.reference_weather",
                       "src.forecast.report_context", "src.forecast.candidates", "src.modeling.pattern_inputs"):
            with self.subTest(module=module):
                specific = [name for name in imports(module)
                            if name.startswith(("src.markets.guangdong", "src.markets.hainan"))]
                self.assertFalse(specific, "请通过 markets.registry 选择市场实现")

    def test_daily_read_only_checks_do_not_depend_on_writers(self):
        writers = {"src.daily", "src.update_data", "src.daily_pilot"}
        for module in ("src.daily_readiness", "src.daily_verify", "src.forecast.comparison", "src.cloud_sync"):
            with self.subTest(module=module):
                self.assertFalse(writers & dependencies(module), "日清只读检查不能依赖日清写入流程")

    def test_frozen_io_does_not_load_experiments_or_http_adapters(self):
        self.assertNotIn("src.modeling.reference_benchmark", dependencies("src.modeling.persistence_forward"))
        self.assertNotIn("src.markets.hainan.settlements", dependencies("src.markets.hainan.store"))
        self.assertNotIn("src.markets.hainan.store", dependencies("src.markets.hainan.forecast_load"))
