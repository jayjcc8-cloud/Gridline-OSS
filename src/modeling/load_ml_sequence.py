"""Train and apply the frozen Guangdong GRU residual model."""

from . import load_ml_fusion as fusion

MAIN = "GRU半量守恒"
FREE = "GRU半量"


def eligible(history, end):
    """Use at most 42 training days visible by the original cutoff."""
    return [f for f in history if str(f["day"]) <= end][-42:]


def features(data, anchor):
    import numpy as np

    scale = data["scale"][:, None]
    seq = data["seq"] / scale[:, :, None]
    context = np.column_stack(
        [
            seq[:, 7],
            anchor / scale,
            data["profile"],
            np.tile((data["temp"] - 22) / 10, (len(scale), 1)),
        ]
    )
    return tuple(np.clip(a, -6, 6).astype("f") for a in (seq[:, 6::-1], context))


def network(context_width):
    import torch
    from torch import nn

    class Net(nn.Module):
        def __init__(self):
            super().__init__()
            self.gru = nn.GRU(24, 24, batch_first=True)
            self.head = nn.Sequential(
                nn.Linear(context_width + 24, 48), nn.ReLU(), nn.Linear(48, 24)
            )

        def forward(self, seq, context):
            _, state = self.gru(seq)
            return self.head(torch.cat((state[0], context), 1))

    return Net()


def fit(rows):
    import numpy as np
    import torch
    from torch import nn

    torch.manual_seed(17)
    x, c, y = [
        torch.from_numpy(np.concatenate([r[k] for r in rows])) for k in ("x", "c", "y")
    ]

    net = network(c.size(1))
    opt = torch.optim.Adam(net.parameters(), lr=0.003)
    loss = nn.SmoothL1Loss(beta=0.1)
    for _ in range(6):
        for idx in torch.randperm(len(x)).split(512):
            opt.zero_grad()
            value = loss(net(x[idx], c[idx]), y[idx])
            value.backward()
            opt.step()
    return net.eval()


def correction(anchor, move, protected, pick):
    import numpy as np

    if pick not in (MAIN, FREE):
        raise ValueError("未知残差调量方式")
    balance = pick == MAIN
    out = fusion.adjust(anchor, anchor + 0.5 * move, protected, balance=balance)
    if not np.array_equal(out[protected], anchor[protected]) or (
        balance and not np.allclose(out.sum(0), anchor.sum(0), rtol=0, atol=1e-8)
    ):
        raise ValueError("大户或组合不守恒")
    return out
