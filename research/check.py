"""Run synthetic Guangdong checks from the source tree in a separate process."""

from pathlib import Path
import sys

from src.forecast.gd_inference import FOLDERS


def main():
    if not __debug__:
        raise RuntimeError("Synthetic checks require assertions. Run without -O.")
    root = Path(__file__).resolve().parent
    sys.path[:0] = [str(root / name) for name in FOLDERS]

    import portfolio_trial
    import validation

    if portfolio_trial.TRAINED is not None:
        raise RuntimeError("Run only against the unconfigured research snapshot.")
    validation.check()
    print("广东研究自检通过，使用合成样本，未加载训练权重。")


if __name__ == "__main__":
    main()
