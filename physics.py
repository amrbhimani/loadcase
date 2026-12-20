"""Closed-form and light numerical mechanics computed from the measured solid.

Formulas, sources and validity limits are listed in README.md ("Grading stages and formulas").
Section coordinates: for a member along global axis a, (u, v) are the other two global axes in
order (x -> (y, z), y -> (x, z), z -> (x, y)). Moments use the "displacement-direction" vector
convention m(s) = sum F_k (a_k - s): curvature kappa = S^-1 m / E, stress = -(p - c) . S^-1 m.
"""
import math

import numpy as np
import scipy.linalg as sla
import scipy.sparse as sp
import scipy.sparse.linalg as spla
from scipy import ndimage

import geom

# ------------------------------------------------------------------ allowables
def k_orient(tension_dir, up, k_z):
    """Hankinson-type interpolation: 1/k = cos^2(phi)/k_z + sin^2(phi), phi = angle to build axis."""
    t = np.asarray(tension_dir, float)
    t = t / np.linalg.norm(t)
    c2 = float(np.dot(t, up)) ** 2
    return 1.0 / (c2 / k_z + (1.0 - c2))


def allow_tension(mat, tension_dir, up, sf, duration):
    kd = mat["k_sustained"] if duration == "sustained" else mat["k_short"]
    return mat["sigma_t"] * k_orient(tension_dir, up, mat["k_z"]) * kd / sf


def allow_compression(mat, sf, duration):
    kd = mat["k_sustained"] if duration == "sustained" else mat["k_short"]
    return mat["sigma_c"] * kd / sf


# ------------------------------------------------------------------ stress concentration
def kt_hole_tension(d_over_D):
    """Central circular hole in a finite-width plate in tension, net-section nominal stress.
    Kt = 3.000 - 3.140 r + 3.667 r^2 - 1.527 r^3 (Peterson-type fit, amesweb), 0 <= r <= 1."""
    r = min(max(d_over_D, 0.0), 0.95)
    return 3.000 - 3.140 * r + 3.667 * r**2 - 1.527 * r**3


def kt_shoulder_tension(D, d, r):
    """Flat bar with opposite shoulder fillets in tension (Pilkey/Peterson fit via amesweb).
    h = (D - d)/2, nominal stress P/(t d). Valid 0.1 <= h/r <= 20; outside, clamped (r small -> h/r=20)."""
    h = (D - d) / 2.0
    if h <= 1e-6:
        return 1.0
    hr = min(max(h / max(r, 1e-6), 0.1), 20.0)
    q = math.sqrt(hr)
    if hr <= 2.0:
        C1 = 1.006 + 1.008 * q - 0.044 * hr
        C2 = -0.115 - 0.584 * q + 0.315 * hr
        C3 = 0.245 - 1.006 * q - 0.257 * hr
        C4 = -0.135 + 0.582 * q - 0.017 * hr
    else:
        C1 = 1.020 + 1.009 * q - 0.048 * hr
        C2 = -0.065 - 0.165 * q - 0.007 * hr
        C3 = -3.459 + 1.266 * q - 0.016 * hr
        C4 = 3.505 - 2.109 * q + 0.069 * hr
    x = 2 * h / D
    return C1 + C2 * x + C3 * x**2 + C4 * x**3


# ------------------------------------------------------------------ torsion (Prandtl stress function on a grid)
def prandtl(T_list, pixel=0.12, max_cells=60000):
    """Saint-Venant torsion of a (possibly multiply connected) section given as triangles (n,3,2).
    Solves div(k grad phi) = -2 with phi = 0 outside; enclosed voids get k = 1e4 (phi ~ constant),
    so J = 2 * integral(phi) includes closed-cell action. Returns (J, g) with tau_max = T * g / J."""
    T = np.concatenate(T_list) if isinstance(T_list, list) else T_list
    lo, hi = T.reshape(-1, 2).min(0), T.reshape(-1, 2).max(0)
    span = hi - lo
    h = max(pixel, math.sqrt(span[0] * span[1] / max_cells))
    nu, nv = int(math.ceil(span[0] / h)) + 4, int(math.ceil(span[1] / h)) + 4
    us = lo[0] - 2 * h + (np.arange(nu) + 0.5) * h
    vs = lo[1] - 2 * h + (np.arange(nv) + 0.5) * h
    mask = np.zeros((nu, nv), bool)
    for tri in T:
        tl, th = tri.min(0), tri.max(0)
        i0, i1 = np.searchsorted(us, tl[0]), np.searchsorted(us, th[0])
        j0, j1 = np.searchsorted(vs, tl[1]), np.searchsorted(vs, th[1])
        if i1 <= i0 or j1 <= j0:
            continue
        U, V = np.meshgrid(us[i0:i1], vs[j0:j1], indexing="ij")
        a, b, c = tri
        d = (b[1] - c[1]) * (a[0] - c[0]) + (c[0] - b[0]) * (a[1] - c[1])
        if abs(d) < 1e-14:
            continue
        l1 = ((b[1] - c[1]) * (U - c[0]) + (c[0] - b[0]) * (V - c[1])) / d
        l2 = ((c[1] - a[1]) * (U - c[0]) + (a[0] - c[0]) * (V - c[1])) / d
        l3 = 1 - l1 - l2
        mask[i0:i1, j0:j1] |= (l1 >= -1e-9) & (l2 >= -1e-9) & (l3 >= -1e-9)
    if mask.sum() < 4:
        return 0.0, 0.0
    lab, n = ndimage.label(~mask)
    border = set(np.unique(np.concatenate([lab[0], lab[-1], lab[:, 0], lab[:, -1]])))
    hole = (~mask) & ~np.isin(lab, list(border))
    k = np.zeros((nu, nv))
    k[mask] = 1.0
    k[hole] = 1e4
    active = mask | hole
    idx = -np.ones((nu, nv), int)
    idx[active] = np.arange(active.sum())
    rows, cols, vals = [], [], []
    rhs = np.full(active.sum(), -2.0 * h * h)   # source also inside voids: gives the Bredt circulation condition
    diag = np.zeros(active.sum())
    I, J = np.nonzero(active)
    for di, dj in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        I2, J2 = I + di, J + dj
        ok = (I2 >= 0) & (I2 < nu) & (J2 >= 0) & (J2 < nv)
        kn = np.where(ok, k[np.clip(I2, 0, nu - 1), np.clip(J2, 0, nv - 1)], 0.0)
        k0 = k[I, J]
        outside = kn == 0
        kf = np.where(outside, 2 * k0, 2 * k0 * kn / np.maximum(k0 + kn, 1e-30))  # phi=0 on the pixel face (h/2)
        diag -= kf
        nb = np.where(ok, idx[np.clip(I2, 0, nu - 1), np.clip(J2, 0, nv - 1)], -1)
        m = nb >= 0
        rows.append(np.arange(len(I))[m]); cols.append(nb[m]); vals.append(kf[m])
    A = sp.csr_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))), shape=(len(I), len(I)))
    A = A + sp.diags(diag)
    phi_a = spla.spsolve(A.tocsc(), rhs)
    phi = np.zeros((nu, nv))
    phi[active] = phi_a
    Jt = 2.0 * phi[active].sum() * h * h
    gu = np.abs(np.diff(phi, axis=0)) / h
    gv = np.abs(np.diff(phi, axis=1)) / h
    mu = mask[1:, :] & mask[:-1, :]
    mv = mask[:, 1:] & mask[:, :-1]
    # boundary-adjacent gradients (to phi=0 outside) using half-cell distance
    outside_px = ~active
    gb = np.where(mask, phi, 0.0) / (h / 2)
    edge = mask & ndimage.binary_dilation(outside_px) & ~outside_px
    vals = []
    if mu.any():
        vals.append(np.percentile(gu[mu], 99.5))
    if mv.any():
        vals.append(np.percentile(gv[mv], 99.5))
    if edge.any():
        vals.append(np.percentile(gb[edge], 90))   # staircase boundary: high percentile, not the max
    g = max(vals) if vals else 0.0
    return float(Jt), float(g)


# ------------------------------------------------------------------ section sets
def slice_member(solid, axis, s0, s1, step=1.0):
    st = geom.stations(solid, axis, s0, s1, step)
    out = []
    for s in st:
        regs = []
        for T in geom.section_regions(solid, axis, s):
            A, c, S = geom.tri_props(T)
            if A < 1e-4:
                continue
            pts = T.reshape(-1, 2)
            regs.append({"A": A, "c": c, "S": S, "T": T, "lo": pts.min(0), "hi": pts.max(0)})
        out.append({"s": s, "regs": regs})
    _region_slopes(out)
    return out


def _match(r, regs):
    best, bd = None, None
    for q in regs:
        if _overlap(r, q):
            dist = np.linalg.norm(r["c"] - q["c"])
            if bd is None or dist < bd:
                best, bd = q, dist
    return best


TAPER_LIMIT = math.radians(35.0)   # steepest surface that is still treated as a taper


def _region_slopes(data):
    """For each region: inclination of its centroid path (alpha_c), of its boundary (alpha_s) and of the
    region as a whole (alpha_m: both edges of its bounding box moving the same way), from the matched region
    at the neighbouring stations. One-sided slopes are combined with min() so a step (flange -> arm) is not
    mistaken for a taper.

    Stress factor: sigma_x / cos^2(alpha) is the stress along a traction-free fibre inclined at alpha. That is
    exact for an inclined member and conservative for a tapered one (Michell's wedge solution gives a surface
    stress of 0.97, 0.91, 0.80, 0.73 times this estimate at 10, 20, 30, 35 degrees). A surface steeper than
    TAPER_LIMIT on a member that is not itself inclined (a fillet, a haunch, a chamfer, a rounded end) is a
    section change, as a step is: its stiffness factor uses the member's own lean (alpha_m), not the centroid
    jump, and its stress factor is held at the TAPER_LIMIT value, 1.49, which stays above the
    wedge result up to about 60 degrees; steeper than that the surface is close to a step, which carries no
    factor. Before grader 2.1 the factor kept growing (58x on an 82 degree fillet run-out) and such a surface
    failed outright wherever the stress passed 30% of the allowable."""
    n = len(data)
    for i, d in enumerate(data):
        for r in d["regs"]:
            sl_c, sl_s, sl_m = [], [], []
            for j in (i - 1, i + 1):
                if j < 0 or j >= n:
                    continue
                q = _match(r, data[j]["regs"])
                ds = abs(data[j]["s"] - d["s"])
                if q is None or ds < 0.01:
                    continue
                dlo, dhi = q["lo"] - r["lo"], q["hi"] - r["hi"]
                sl_c.append(np.abs(q["c"] - r["c"]).max() / ds)
                sl_s.append(max(np.abs(dlo).max(), np.abs(dhi).max()) / ds)
                sl_m.append(float(np.where(dlo * dhi > 0, np.minimum(np.abs(dlo), np.abs(dhi)), 0.0).max()) / ds)
            c = min(sl_c) if sl_c else 0.0
            sfc = min(sl_s) if sl_s else 0.0
            r["alpha_c"] = math.atan(c)
            r["alpha_s"] = math.atan(sfc)
            r["alpha_m"] = math.atan(min(sl_m) if sl_m else 0.0)
            a = max(r["alpha_c"], r["alpha_s"])
            r["section_change"] = a > TAPER_LIMIT and r["alpha_m"] <= TAPER_LIMIT
            if r["section_change"]:
                a = TAPER_LIMIT
            r["alpha_v"] = a                             # angle behind the stress factor and the validity check
            # axial/bending stiffness of an inclined member; at a section change the centroid jumps because the
            # section grows on one side, not because the member leans, so only the member's own lean counts
            r["kfac"] = math.cos(r["alpha_m"] if r["section_change"] else r["alpha_c"]) ** 4
            r["sfac"] = 1.0 / math.cos(a) ** 2           # stress along the inclined fibre


def weights(svals, s0, s1):
    s = np.asarray(svals)
    mids = (s[1:] + s[:-1]) / 2
    left = np.concatenate([[s0], mids])
    right = np.concatenate([mids, [s1]])
    return right - left


def Smat(S):
    return np.array([[S[0], S[1]], [S[1], S[2]]])


def composite(regs, use_k=True):
    """Composite area/centroid/second-moment matrix; inclined regions are softened by kfac = cos^4(alpha)."""
    kf = [(r.get("kfac", 1.0) if use_k else 1.0) for r in regs]
    A = sum(k * r["A"] for k, r in zip(kf, regs))
    c = sum(k * r["A"] * r["c"] for k, r in zip(kf, regs)) / A
    S = np.zeros((2, 2))
    for k, r in zip(kf, regs):
        d = r["c"] - c
        S += k * (Smat(r["S"]) + r["A"] * np.outer(d, d))
    return A, c, S


def _overlap(a, b, tol=0.05):
    return bool(np.all(a["lo"] - tol <= b["hi"]) and np.all(b["lo"] - tol <= a["hi"]))


# ------------------------------------------------------------------ beam statics
def moment_shear(s, loads, support):
    """m(s), V(s) (2-vectors, displacement-direction convention) and torque T(s) about point (0,0)
    contributions are returned as list of (F, a, at) for the caller to compute torque."""
    m = np.zeros(2)
    V = np.zeros(2)
    for L in loads:
        F = np.asarray(L["F"], float) if L["kind"] == "point" else None
        if L["kind"] == "point":
            if L["s"] > s:
                m += F * (L["s"] - s)
                V += F
        else:
            w = np.asarray(L["w"], float)
            a, b = max(L["s_from"], s), L["s_to"]
            if b > a:
                m += w * ((b - s) ** 2 - (a - s) ** 2) / 2
                V += w * (b - a)
    if support["type"] == "simple":
        sa, sb = support["a"], support["b"]
        Rb = np.zeros(2)
        for L in loads:
            if L["kind"] == "point":
                Rb += np.asarray(L["F"], float) * (L["s"] - sa) / (sb - sa)
            else:
                w = np.asarray(L["w"], float)
                tot = w * (L["s_to"] - L["s_from"])
                Rb += tot * ((L["s_from"] + L["s_to"]) / 2 - sa) / (sb - sa)
        if s < sb:
            m -= Rb * (sb - s)
            V -= Rb
    return m, V


def torque(s, c, loads, support):
    """Torque about the member axis through the local centroid c (u, v) from loads beyond s."""
    T = 0.0
    for L in loads:
        at = np.asarray(L.get("at", c), float)
        r = at - c
        if L["kind"] == "point":
            if L["s"] > s:
                F = np.asarray(L["F"], float)
                T += r[0] * F[1] - r[1] * F[0]
        else:
            a, b = max(L["s_from"], s), L["s_to"]
            if b > a:
                F = np.asarray(L["w"], float) * (b - a)
                T += r[0] * F[1] - r[1] * F[0]
    if support["type"] == "simple":
        return 0.0  # torsion in simply supported items not modelled (none use it)
    return T


# ------------------------------------------------------------------ beam engine
def beam_analysis(solid, cfg, mat, up, sf, duration, notes):
    """Bending member: cantilever (fixed at support s) or simply supported (a, b).
    Returns dict of checks {name: {"ok", "value", "limit", ...}} plus diagnostics."""
    axis = cfg["axis"]
    sup = cfg["support"]
    s0 = sup["s"] if sup["type"] == "cantilever" else sup["a"]
    s1 = cfg["s_end"]
    E, G = mat["E"], mat["G"]
    data = slice_member(solid, axis, s0, s1, cfg.get("step", 1.0))
    if not data:
        return {"beam_section": {"ok": False, "note": "no material along the span"}}, {}
    # s_end is only how far the grader looks (usually the envelope). The part has to reach the last load,
    # support or measured point, and may stop anywhere after it: empty stations beyond that point are dropped.
    need = [s0] + [sup[x] for x in ("a", "b") if x in sup]
    for L in cfg.get("loads", []):
        need += [L[x] for x in ("s", "a", "b") if x in L]
    need += [x["s"] for x in cfg.get("deflections", []) + cfg.get("twists", [])]
    if "stiffness" in cfg:
        need.append(cfg["stiffness"]["s"])
    s_need = max(need)
    n_all = len(data)
    while len(data) > 1 and not data[-1]["regs"] and data[-1]["s"] > s_need + 1e-6:
        data.pop()
    if len(data) < n_all:
        s1 = data[-1]["s"]
    sv = np.array([d["s"] for d in data])
    wts = weights(sv, s0, s1)
    checks, diag = {}, {}
    empty = [d["s"] for d in data if not d["regs"]]
    if empty:
        checks["load_path"] = {"ok": False, "note": f"no material at s = {empty[0]:.2f} (part does not span)"}
        return checks, diag

    # ---- members: split stations into single-region and multi-region runs
    n = len(data)
    multi = [len(d["regs"]) > 1 for d in data]
    runs, i = [], 0
    while i < n:
        if multi[i]:
            j = i
            while j + 1 < n and multi[j + 1]:
                j += 1
            runs.append((i, j))
            i = j + 1
        else:
            i += 1
    # per-station effective properties
    for d in data:
        d["use"] = list(range(len(d["regs"])))
        d["member"] = [0] * len(d["regs"])
    run_info = []
    for (i0, i1) in runs:
        nodes = [(i, r) for i in range(i0, i1 + 1) for r in range(len(data[i]["regs"]))]
        parent = {nd: nd for nd in nodes}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x
        for i in range(i0, i1):
            for r in range(len(data[i]["regs"])):
                for q in range(len(data[i + 1]["regs"])):
                    if _overlap(data[i]["regs"][r], data[i + 1]["regs"][q]):
                        a, b = find((i, r)), find((i + 1, q))
                        if a != b:
                            parent[a] = b
        comps = {}
        for nd in nodes:
            comps.setdefault(find(nd), []).append(nd)
        members = list(comps.values())
        fixed_start = (i0 == 0 and sup["type"] == "cantilever")
        info = []
        for mi, mem in enumerate(members):
            imin = min(i for i, _ in mem)
            imax = max(i for i, _ in mem)
            def joined(i_edge, i_nb):
                if i_nb < 0 or i_nb >= n:
                    return False
                return any(_overlap(data[i_edge]["regs"][r], q) for (ii, r) in mem if ii == i_edge
                           for q in data[i_nb]["regs"])
            js = fixed_start if imin == 0 else joined(imin, imin - 1)
            je = joined(imax, imax + 1)
            info.append({"nodes": mem, "js": js, "je": je, "imin": imin, "imax": imax})
        good = [m for m in info if m["js"] and m["je"]]
        if not good:
            # members joined at one end only (e.g. a run reaching the free end): keep the stiffest
            cand = [m for m in info if m["js"] or m["je"]] or info
            def stiff(m):
                return min(Smat(data[i]["regs"][r]["S"])[1, 1] + Smat(data[i]["regs"][r]["S"])[0, 0]
                           for i, r in m["nodes"])
            good = [max(cand, key=stiff)]
            if len(info) > 1:
                notes.append(f"s={data[i0]['s']:.1f}..{data[i1]['s']:.1f}: separate members not joined at both ends; only the stiffest counted")
        dangling = [m for m in info if m not in good]
        if dangling and len(good) >= 1 and len(info) > len(good):
            notes.append(f"s={data[i0]['s']:.1f}..{data[i1]['s']:.1f}: {len(dangling)} unjoined member(s) ignored (carry no load)")
        for i in range(i0, i1 + 1):
            data[i]["use"] = []
            data[i]["member"] = []
        for mi, m in enumerate(good):
            for (i, r) in m["nodes"]:
                data[i]["use"].append(r)
                data[i]["member"].append(mi)
        run_info.append({"i0": i0, "i1": i1, "nmem": len(good)})
        # inclination inside a run = least-squares slope of each region chain's centroid path, so curved
        # paths around an opening (hole stubs) do not count as inclined members, while truss struts do
        chains = {}
        prev = {}
        cid = 0
        for i in range(i0, i1 + 1):
            cur = {}
            used = set()
            for r, rg in enumerate(data[i]["regs"]):
                best, bd = None, None
                for pr, (prg, pc) in prev.items():
                    if pc in used or not _overlap(rg, prg):
                        continue
                    dd = np.linalg.norm(rg["c"] - prg["c"])
                    if bd is None or dd < bd:
                        best, bd = pc, dd
                if best is None:
                    best = cid
                    cid += 1
                used.add(best)
                chains.setdefault(best, []).append((data[i]["s"], rg))
                cur[r] = (rg, best)
            prev = cur
        for ch in chains.values():
            ss = np.array([x for x, _ in ch])
            cc = np.array([rg["c"] for _, rg in ch])
            if len(ss) >= 3 and ss.max() - ss.min() > 0.5:
                sl = max(abs(np.polyfit(ss, cc[:, 0], 1)[0]), abs(np.polyfit(ss, cc[:, 1], 1)[0]))
            else:
                sl = 0.0
            al = math.atan(sl)
            for _, rg in ch:
                rg["alpha_c"] = rg["alpha_s"] = rg["alpha_m"] = rg["alpha_v"] = al
                rg["section_change"] = False
                rg["kfac"] = math.cos(al) ** 4
                rg["sfac"] = 1.0 / math.cos(al) ** 2

    for d in data:
        regs = [d["regs"][r] for r in d["use"]]
        if not regs:
            d["A"], d["c"], d["S"] = 0.0, np.zeros(2), np.zeros((2, 2))
            continue
        A, c, S = composite(regs)
        d["A"], d["c"], d["S"] = A, c, S
        d["Sown"] = sum(r.get("kfac", 1.0) * Smat(r["S"]) for r in regs)
        d["members"] = {}
        for r, mi in zip(d["use"], d["member"]):
            d["members"].setdefault(mi, []).append(d["regs"][r])

    # ---- load systems (actual and unit loads) -> energy-consistent deflection
    loads = [dict(L) for L in cfg["loads"]]
    stiff_cfg = cfg.get("stiffness")
    defl_cfgs = list(cfg.get("deflections", []))

    def solve_system(lds):
        """Per-station internal moment split for one load system. Returns arrays:
        mloc (n,2) moment carried by own bending, Nmem dict run->(nmem,) axial forces, V (n,2), T (n,)."""
        mfull = np.zeros((n, 2))
        V = np.zeros((n, 2))
        Tq = np.zeros(n)
        for i, d in enumerate(data):
            mfull[i], V[i] = moment_shear(d["s"], lds, sup)
            Tq[i] = torque(d["s"], d["c"], lds, sup)
        mloc = mfull.copy()
        Nsol = {}
        for ri, run in enumerate(run_info):
            if run["nmem"] < 2:
                continue
            idx = list(range(run["i0"], run["i1"] + 1))
            k = run["nmem"]
            # unknowns N_1..N_k with sum N = 0  -> parametrise N = B y, B (k, k-1)
            B = np.zeros((k, k - 1))
            for j in range(k - 1):
                B[j, j] = 1.0
                B[k - 1, j] = -1.0
            H = np.zeros((k - 1, k - 1))
            g = np.zeros(k - 1)
            for i in idx:
                d = data[i]
                Sinv = np.linalg.inv(d["Sown"])
                Em = np.zeros((2, k))
                flex = np.zeros(k)
                for mi in range(k):
                    rr = d["members"].get(mi)
                    if not rr:
                        flex[mi] = 0.0
                        continue
                    Am = sum(r["A"] for r in rr)
                    cm = sum(r["A"] * r["c"] for r in rr) / Am
                    Em[:, mi] = cm
                    flex[mi] = 1.0 / sum(r.get("kfac", 1.0) * r["A"] for r in rr)
                EB = Em @ B
                H += wts[i] * (EB.T @ Sinv @ EB + B.T @ np.diag(flex) @ B)
                g += wts[i] * (EB.T @ Sinv @ mfull[i])
            y = np.linalg.solve(H + 1e-12 * np.eye(k - 1), g)
            N = B @ y
            Nsol[ri] = N
            for i in idx:
                d = data[i]
                for mi in range(k):
                    rr = d["members"].get(mi)
                    if rr:
                        Am = sum(r["A"] for r in rr)
                        cm = sum(r["A"] * r["c"] for r in rr) / Am
                        mloc[i] -= N[mi] * cm
        return mloc, Nsol, V, Tq

    # shear area and J at stations
    for i, d in enumerate(data):
        if d["A"] <= 0:
            continue
        regs = [d["regs"][r] for r in d["use"]]
        Tall = np.concatenate([r["T"] for r in regs])
        # A_s for v-direction shear = I_uu-free: I * b / Q at the centroidal level (conservative)
        Ivv = d["S"][1, 1]
        b = geom.chord_length(Tall, d["c"][1], along=0)
        above = geom.clip_half(Tall, np.array([0.0, 1.0]), d["c"][1])
        Q = 0.0
        if len(above):
            Aa, ca, _ = geom.tri_props(above)
            Q = Aa * (ca[1] - d["c"][1])
        if len(d["use"]) > 1:      # station inside a multi-member run: average-type shear
            d["As"] = d["A"] / 1.5
            d["tau_v_coef"] = 1.5 / d["A"]
        else:
            d["As"] = Ivv * b / Q if Q > 0 and b > 0 else d["A"] * 0.5
            d["tau_v_coef"] = Q / (Ivv * b) if Q > 0 and b > 0 else 2.0 / d["A"]
    need_J = cfg.get("torsion", False) or cfg.get("ltb") is not None
    if need_J:
        # J at a subset of stations (grid Prandtl solve is the expensive step)
        cand = sorted(set(list(range(0, n, max(1, n // 12))) + [n - 1]))
        for d in data:
            d["J"] = None
        for i in cand:
            d = data[i]
            if d["A"] <= 0:
                continue
            Jsum, gmax = 0.0, 0.0
            for r in d["use"]:
                Jr, gr = prandtl([d["regs"][r]["T"]])
                Jsum += Jr
                gmax = max(gmax, gr / max(Jr, 1e-12))
            d["J"], d["tau_t_coef"] = Jsum, gmax * 0 + gmax  # tau = T * coef, coef = g/J per region (conservative)
        # interpolate J by nearest computed station from below and above (take the min: conservative)
        known = [i for i in cand if data[i].get("J")]
        for i, d in enumerate(data):
            if d.get("J") is None and known:
                lo = max([k for k in known if k <= i], default=known[0])
                hi = min([k for k in known if k >= i], default=known[-1])
                d["J"] = min(data[lo]["J"], data[hi]["J"])
                d["tau_t_coef"] = max(data[lo]["tau_t_coef"], data[hi]["tau_t_coef"])
        # make sure an abrupt neck is not skipped by interpolation: scale by area ratio^2 (J ~ A^2 for similar shapes)
        for i, d in enumerate(data):
            if i in cand or d["A"] <= 0:
                continue
            ref = min(known, key=lambda k: abs(k - i))
            ratio = d["A"] / data[ref]["A"]
            if ratio < 0.9:
                d["J"] = min(d["J"], data[ref]["J"] * ratio**2)

    def energy(sysA, sysB):
        mA, NA, VA, TA = sysA
        mB, NB, VB, TB = sysB
        tot = 0.0
        in_run = np.zeros(n, bool)
        for run in run_info:
            if run["nmem"] >= 2:
                in_run[run["i0"]:run["i1"] + 1] = True
        for i, d in enumerate(data):
            if d["A"] <= 0:
                return math.inf
            Sb = d["Sown"] if in_run[i] else d["S"]
            Sinv = np.linalg.inv(Sb)
            tot += wts[i] * (mB[i] @ Sinv @ mA[i]) / E
            tot += wts[i] * (VB[i] @ VA[i]) / (G * d["As"])
            if need_J and cfg.get("torsion", False) and d.get("J"):
                tot += wts[i] * TA[i] * TB[i] / (G * d["J"])
        for ri, run in enumerate(run_info):
            if ri in NA and ri in NB:
                for i in range(run["i0"], run["i1"] + 1):
                    d = data[i]
                    for mi, rr in d["members"].items():
                        Am = sum(r["A"] for r in rr)
                        tot += wts[i] * NA[ri][mi] * NB[ri][mi] / (E * Am)
        return tot

    actual = solve_system(loads)
    unit_cache = {}

    def unit_system(s, dvec, at):
        key = (round(s, 4), tuple(np.round(dvec, 6)), None if at is None else tuple(at))
        if key not in unit_cache:
            L = {"kind": "point", "s": s - 1e-9, "F": list(dvec)}
            if at is not None:
                L["at"] = list(at)
            unit_cache[key] = solve_system([L])
        return unit_cache[key]

    # ---- stiffness band (spring items): scale loads so that the imposed displacement is reached
    scale = 1.0
    if stiff_cfg:
        dvec = np.asarray(stiff_cfg["dir"], float)
        us = unit_system(stiff_cfg["s"], dvec, stiff_cfg.get("at"))
        c = energy(us, us)
        k = 1.0 / c if c > 0 else 0.0
        ok = stiff_cfg["k_min"] <= k <= stiff_cfg["k_max"]
        checks["stiffness"] = {"ok": ok, "value": round(k, 3), "limit": [stiff_cfg["k_min"], stiff_cfg["k_max"]],
                               "unit": "N/mm"}
        loads = [{"kind": "point", "s": stiff_cfg["s"] - 1e-9, "F": list(dvec * k * stiff_cfg["disp"]),
                  **({"at": stiff_cfg["at"]} if stiff_cfg.get("at") else {})}]
        actual = solve_system(loads)
        diag["force_at_imposed_disp_N"] = round(k * stiff_cfg["disp"], 2)

    for dc in defl_cfgs:
        dvec = np.asarray(dc["dir"], float)
        us = unit_system(dc["s"], dvec, dc.get("at"))
        dval = energy(actual, us)
        lim = dc["max"]
        ok = dval <= lim * 1.0
        if "min" in dc:
            ok = ok and dval >= dc["min"]
        checks[f"deflection:{dc.get('label', dc['s'])}"] = {"ok": bool(ok), "value": round(dval, 4), "limit": lim, "unit": "mm"}

    # ---- twist (torsion items): phi(s) = integral T / (G J)
    for tc in cfg.get("twists", []):
        _, _, _, Tq_ = actual
        phi = 0.0
        for i, d in enumerate(data):
            if d["s"] <= tc["s"] and d.get("J"):
                phi += wts[i] * Tq_[i] / (G * d["J"])
        deg = abs(math.degrees(phi))
        checks[f"twist:{tc.get('label', tc['s'])}"] = {"ok": deg <= tc["max_deg"], "value": round(deg, 4),
                                                       "limit": tc["max_deg"], "unit": "deg"}

    # ---- stresses
    mloc, Nsol, Vv, Tq = actual
    beam_dir = geom.unit(axis)
    sig_t_allow = allow_tension(mat, beam_dir, up, sf, duration)
    sig_c_allow = allow_compression(mat, sf, duration)
    tau_allow = mat["shear_ratio"] * sig_t_allow
    smax_t, smax_c, where_t, tau_t_max, tau_v_max = 0.0, 0.0, None, 0.0, 0.0
    in_run_member = {}
    for ri, run in enumerate(run_info):
        if run["nmem"] >= 2:
            for i in range(run["i0"], run["i1"] + 1):
                in_run_member[i] = ri
    max_taper = 0.0

    def region_sigma(i, r, pts):
        """Bending/axial stress at points of region r at station i: x-stress (with the inclined-member
        stiffness factor) divided by cos^2 of the fibre inclination."""
        d = data[i]
        if i in in_run_member:
            ri = in_run_member[i]
            mi = [m for m, rr in d["members"].items() if any(q is r for q in rr)][0]
            rr = d["members"][mi]
            Am = sum(q.get("kfac", 1.0) * q["A"] for q in rr)
            cm = sum(q["A"] * q["c"] for q in rr) / sum(q["A"] for q in rr)
            N = Nsol[ri][mi] if ri in Nsol else 0.0
            base = N / Am - (pts - cm) @ np.linalg.inv(d["Sown"]) @ mloc[i]
        else:
            base = -(pts - d["c"]) @ np.linalg.inv(d["S"]) @ mloc[i]
        return base * r.get("kfac", 1.0) * r.get("sfac", 1.0)

    taper_hot, n_change = 0.0, 0
    for i, d in enumerate(data):
        if d["A"] <= 0:
            continue
        for ridx in d["use"]:
            r = d["regs"][ridx]
            max_taper = max(max_taper, math.degrees(max(r.get("alpha_s", 0), r.get("alpha_c", 0))))
            tap = math.degrees(r.get("alpha_v", max(r.get("alpha_s", 0), r.get("alpha_c", 0))))
            n_change += bool(r.get("section_change"))
            sig = region_sigma(i, r, r["T"].reshape(-1, 2))
            if np.abs(sig).max() > 0.3 * sig_t_allow:
                taper_hot = max(taper_hot, tap)
            if sig.max() > smax_t:
                smax_t, where_t = float(sig.max()), d["s"]
            smax_c = max(smax_c, float(-sig.min()))
        tau_v_max = max(tau_v_max, float(np.linalg.norm(Vv[i]) * d["tau_v_coef"]))
        if need_J and cfg.get("torsion", False) and d.get("J"):
            tau_t_max = max(tau_t_max, abs(Tq[i]) * d["tau_t_coef"])
    sig_vm = math.sqrt(smax_t**2 + 3 * tau_t_max**2)
    checks["bending_tension"] = {"ok": sig_vm <= sig_t_allow, "value": round(sig_vm, 3), "limit": round(sig_t_allow, 3),
                                 "unit": "MPa", "at_s": where_t, "note": "von Mises of max bending tension and torsion shear"}
    checks["bending_compression"] = {"ok": smax_c <= sig_c_allow, "value": round(smax_c, 3), "limit": round(sig_c_allow, 3), "unit": "MPa"}
    checks["shear"] = {"ok": (tau_t_max + tau_v_max) <= tau_allow, "value": round(tau_t_max + tau_v_max, 3),
                       "limit": round(tau_allow, 3), "unit": "MPa"}
    diag["max_taper_deg"] = round(max_taper, 1)
    diag["section_change_regions"] = n_change   # surfaces over 35 deg treated as section changes (factor held at 1.49)
    diag["runs"] = [{"s": [round(sv[r['i0']], 2), round(sv[r['i1']], 2)], "members": r["nmem"]} for r in run_info]
    diag["n_stations"] = n
    diag["sig_t_allow"] = round(sig_t_allow, 3)
    # validity limits of beam theory
    if taper_hot > 35.0:
        checks["beam_validity"] = {"ok": False, "value": round(taper_hot, 1), "limit": 35.0,
                                   "note": "member inclined beyond beam-theory validity; FEA hook disabled -> conservative fail"}
    # notches: a section change whose outline dips and rises again (a V or rounded groove cut into a face) is a
    # notch, and beam theory has no Kt for notches in bending, so a stressed notch still fails conservatively, as
    # every steep surface did in grader 2.0. Fillets, haunches and chamfers only grow or shrink the outline one way.
    notch = notch_in_beam(data, lambda i, r: region_sigma(i, r, r["T"].reshape(-1, 2)), 0.3 * sig_t_allow)
    if notch is not None:
        checks["beam_validity"] = {"ok": False, "value": notch["depth"], "limit": 0.05, "unit": "mm",
                                   "note": f"notch {notch['depth']:.2f} mm deep at s = {notch['s']:.2f} under stress: no "
                                           "closed-form Kt for notches in bending; FEA hook disabled -> conservative fail"}
    # ---- holes inside the span: Kt on local bending stress
    def stress_pts(i, pts):
        d = data[i]
        pts = np.atleast_2d(pts)
        out = []
        for p in pts:
            best, br = None, None
            for ridx in d["use"]:
                r = d["regs"][ridx]
                dist = np.linalg.norm(np.clip(p, r["lo"], r["hi"]) - p)
                if best is None or dist < best:
                    best, br = dist, r
            out.append(float(region_sigma(i, br, p[None, :])[0]))
        return np.array(out)

    def composite_stress_pts(i, pts):
        d = data[i]
        mfull, _ = moment_shear(d["s"], loads, sup)
        A, c, S = composite([d["regs"][r] for r in d["use"]])
        return -(np.atleast_2d(pts) - c) @ np.linalg.inv(S) @ mfull

    kt_checks = hole_kt_in_beam(solid, data, cfg, composite_stress_pts, axis, s0, s1, notes)
    for k, v in kt_checks.items():
        v["limit"] = round(sig_t_allow, 3)
        v["ok"] = v["value"] <= sig_t_allow
        checks[k] = v
    # ---- lateral-torsional buckling
    if cfg.get("ltb") is not None:
        ltb = ltb_check(data, cfg, loads, sup, s0, s1, wts, E, G, sf)
        if ltb:
            checks["lateral_torsional_buckling"] = ltb
    # ---- wall screws (tension from the root moment, pull-through of the flange under the head)
    diag["root_moment"] = [round(x, 1) for x in actual[0][0]] if n else None
    diag["_data"] = data
    diag["_actual"] = actual
    return checks, diag


def notch_in_beam(data, sigma_of, sig_hot, tol=0.05):
    """First stressed notch along the member, or None. A run of stations with steep section-change regions (gaps of
    up to 1 mm allowed, since the bottom of a V reads flat) is a notch when, over the run and one station either side, the outline's upper edge dips below both ends (or the
    lower edge rises above both) by more than tol, in either section direction. Holes do not move the outline."""
    n = len(data)
    lo = np.array([np.min([r["lo"] for r in d["regs"]], axis=0) if d["regs"] else [np.nan, np.nan] for d in data])
    hi = np.array([np.max([r["hi"] for r in d["regs"]], axis=0) if d["regs"] else [np.nan, np.nan] for d in data])
    steep = [any(r.get("section_change") for r in d["regs"]) for d in data]
    i = 0
    while i < n:
        if not steep[i]:
            i += 1
            continue
        j = i
        while True:   # extend over steep stations, and over gaps of up to 1 mm (the bottom of a V reads flat)
            nxt = next((m for m in range(j + 1, n) if steep[m]), None)
            if nxt is None or data[nxt]["s"] - data[j]["s"] > 1.0 + 1e-9:
                break
            j = nxt
        a, b = max(i - 1, 0), min(j + 1, n - 1)
        for k in range(2):
            dip = min(hi[a, k], hi[b, k]) - np.nanmin(hi[a:b + 1, k])
            rise = np.nanmax(lo[a:b + 1, k]) - max(lo[a, k], lo[b, k])
            depth = max(dip, rise)
            if depth > tol:
                hot = max((float(np.abs(sigma_of(m, r)).max()) for m in range(i, j + 1) for r in data[m]["regs"]
                           if r.get("section_change")), default=0.0)
                if hot > sig_hot:
                    m = int(np.nanargmin(hi[a:b + 1, k]) if dip >= rise else np.nanargmax(lo[a:b + 1, k])) + a
                    return {"depth": round(float(depth), 3), "s": float(data[m]["s"])}
        i = j + 1
    return None


def hole_kt_in_beam(solid, data, cfg, stress_pts, axis, s0, s1, notes):
    """For each full bore whose axis is perpendicular to the member axis and that lies inside the span,
    peak stress = Kt(d/D) x net-section bending stress at the hole edge farthest from the neutral axis."""
    out = {}
    k = geom.AX[axis]
    holes = find_bores(solid)
    sv = np.array([d["s"] for d in data])
    for hi, h in enumerate(holes):
        if abs(h["d"][k]) > 0.1:
            continue  # hole along the member axis (e.g. wall screws)
        sc = h["c"][k]
        if not (s0 + 2.0 < sc < s1 - 0.5):
            continue
        i = int(np.argmin(np.abs(sv - sc)))
        d = data[i]
        if d["A"] <= 0:
            continue
        uv = geom.PERP[axis]
        hc = np.array([h["c"][uv[0]], h["c"][uv[1]]])
        hdir = np.array([h["d"][uv[0]], h["d"][uv[1]]])
        wdir = np.array([-hdir[1], hdir[0]])          # in-section direction across the hole
        # width D of the material strip containing the hole, measured along wdir through the hole centre
        regs = [d["regs"][r] for r in d["use"]]
        Tall = np.concatenate([r["T"] for r in regs])
        along = 0 if abs(wdir[0]) > abs(wdir[1]) else 1
        level = hc[1 - along]
        segs = _segments(Tall, level, along)
        r = h["r"]
        strip = _hole_strip(segs, hc[along])
        if strip is None:
            continue
        gap, lig_l, lig_r = strip
        cmin = max(min(lig_l, lig_r), 0.0)
        Deff = gap + 2 * cmin
        Kt = kt_hole_tension(gap / Deff) if Deff > 0 else 3.0
        half = (h["s"][1] - h["s"][0]) / 2
        ts = np.linspace(-half + 0.05, half - 0.05, 9) if half > 0.1 else np.array([0.0])
        edge_pts = np.array([hc + t * hdir + sg * r * wdir for t in ts for sg in (-1, 1)])
        sig = float(np.max(stress_pts(i, edge_pts)))
        sig_peak = Kt * max(sig, 0.0) if cmin > 0 else math.inf
        out[f"hole_kt:{hi}"] = {"value": round(sig_peak, 3), "unit": "MPa",
                                "note": f"bore d={2*r:.2f} at s={sc:.1f}, Kt={Kt:.2f} (d/D={gap/Deff:.2f})"}
    return out


def _hole_strip(segs, cpos):
    """Gap in the merged material intervals that contains cpos (the hole chord at this station) and the
    ligaments on either side: (gap, lig_left, lig_right) or None."""
    for a, b in zip(segs[:-1], segs[1:]):
        if a[1] - 1e-6 <= cpos <= b[0] + 1e-6:
            return b[0] - a[1], a[1] - a[0], b[1] - b[0]
    return None


def _segments(T, level, along):
    """Material intervals of the line {coord[1-along] = level} through triangles, merged."""
    other = 1 - along
    iv = []
    for tri in T:
        vs = tri[:, other]
        if vs.max() < level or vs.min() > level:
            continue
        pts = []
        for i in range(3):
            P, Q = tri[i], tri[(i + 1) % 3]
            if (P[other] - level) * (Q[other] - level) <= 0 and P[other] != Q[other]:
                t = (level - P[other]) / (Q[other] - P[other])
                pts.append(P[along] + t * (Q[along] - P[along]))
        if len(pts) >= 2:
            iv.append((min(pts), max(pts)))
    iv.sort()
    merged = []
    for a, b in iv:
        if merged and a <= merged[-1][1] + 1e-6:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def ltb_check(data, cfg, loads, sup, s0, s1, wts, E, G, sf):
    """Elastic lateral-torsional buckling (Timoshenko & Gere): W_cr = C sqrt(E I_lat G J) / L^2 with
    C = 4.013 (cantilever, tip load), 12.85 (cantilever, UDL total), 16.93 (simple, central load),
    28.3 (simple, UDL total). Section values: span-average of sqrt(E I_lat G J). Top-surface loading
    (destabilising) is covered by a 0.8 factor. Interaction: sum W_i / W_cr,i <= 1/SF. The section value is the
    harmonic mean of sqrt(E I_lat G J) over the span (weak stretches dominate, as in a series spring)."""
    L = s1 - s0
    vals, ww = [], []
    for i, d in enumerate(data):
        if d["A"] <= 0 or not d.get("J"):
            continue
        S = d["S"]
        # lateral bending stiffness = stiffness for displacement in u (loads act in v)
        I_lat = S[0, 0] - S[0, 1] ** 2 / S[1, 1]
        vals.append(math.sqrt(max(E * I_lat, 0) * G * d["J"]))
        ww.append(wts[i])
    if not vals:
        return None
    # harmonic mean over the span: stiff local regions (the wall flange) must not dominate
    root = float(np.sum(ww) / np.sum(np.asarray(ww) / np.maximum(vals, 1e-12)))
    ratio_max = max((d["S"][1, 1] / max(d["S"][0, 0], 1e-9)) for d in data if d["A"] > 0)
    if ratio_max < 1.5:
        return {"ok": True, "value": 0.0, "limit": 1.0, "note": "compact section: LTB not relevant"}
    fac = 0.8 if cfg["ltb"].get("load_on_top", True) else 1.0
    util = 0.0
    for Ld in loads:
        if Ld["kind"] == "point":
            W = abs(Ld["F"][1])
            C = 4.013 if sup["type"] == "cantilever" else 16.93
        else:
            W = abs(Ld["w"][1]) * (Ld["s_to"] - Ld["s_from"])
            C = 12.85 if sup["type"] == "cantilever" else 28.3
        Wcr = fac * C * root / L**2
        util += W / Wcr
    return {"ok": util * sf <= 1.0, "value": round(util * sf, 3), "limit": 1.0,
            "note": f"SF x sum(W/W_cr) with harmonic-mean sqrt(EI_lat GJ) = {root:.3g}"}


# ------------------------------------------------------------------ bores (full-circle cylindrical holes)
def find_bores(solid):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    groups = []
    for f in solid.Faces():
        if f.geomType() != "CYLINDER":
            continue
        surf = BRepAdaptor_Surface(f.wrapped)
        cyl = surf.Cylinder()
        ax = cyl.Axis()
        d = np.array([ax.Direction().X(), ax.Direction().Y(), ax.Direction().Z()])
        k = int(np.argmax(np.abs(d)))
        if d[k] < 0:
            d = -d
        p = np.array([ax.Location().X(), ax.Location().Y(), ax.Location().Z()])
        umin, umax, vmin, vmax = f._uvBounds()
        r = cyl.Radius()
        # material side: probe just inside the surface toward the axis
        um, vm = (umin + umax) / 2, (vmin + vmax) / 2
        q = surf.Value(um, vm)
        on = np.array([q.X(), q.Y(), q.Z()])
        foot = p + d * np.dot(on - p, d)
        probe = on + (foot - on) / max(np.linalg.norm(foot - on), 1e-9) * min(0.05, r / 4)
        s_vals = []
        for vv in (vmin, vmax):
            qq = surf.Value(um, vv)
            s_vals.append(float(np.dot(np.array([qq.X(), qq.Y(), qq.Z()]), d)))
        pp = p - np.dot(p, d) * d
        for g in groups:
            if abs(g["r"] - r) < 1e-3 and np.allclose(g["d"], d, atol=1e-4) and np.allclose(g["pp"], pp, atol=1e-3):
                g["span"] += umax - umin
                g["s"] = (min(g["s"][0], *s_vals), max(g["s"][1], *s_vals))
                break
        else:
            groups.append({"r": r, "d": d, "pp": pp, "span": umax - umin, "s": (min(s_vals), max(s_vals)), "probe": probe})
    out = []
    for g in groups:
        if g["span"] < 2 * math.pi - 0.05:
            continue
        if geom.inside_strict(solid, g["probe"]):
            continue  # boss, not a bore
        smid = (g["s"][0] + g["s"][1]) / 2
        out.append({"r": g["r"], "d": g["d"], "c": g["pp"] + smid * g["d"], "s": g["s"]})
    return out


# ------------------------------------------------------------------ columns
def buckling_fe(EI, L, bc, n_el=None):
    """Linear buckling load of a column with element-wise EI (n_el elements over L), Hermite beam
    elements with consistent geometric stiffness. bc: fixed-free, pinned-pinned, fixed-pinned, fixed-fixed."""
    EI = np.asarray(EI, float)
    ne = len(EI)
    le = L / ne
    ndof = 2 * (ne + 1)
    K = np.zeros((ndof, ndof))
    KG = np.zeros((ndof, ndof))
    for e in range(ne):
        k = EI[e] / le**3 * np.array([[12, 6 * le, -12, 6 * le], [6 * le, 4 * le**2, -6 * le, 2 * le**2],
                                       [-12, -6 * le, 12, -6 * le], [6 * le, 2 * le**2, -6 * le, 4 * le**2]])
        g = 1 / (30 * le) * np.array([[36, 3 * le, -36, 3 * le], [3 * le, 4 * le**2, -3 * le, -le**2],
                                       [-36, -3 * le, 36, -3 * le], [3 * le, -le**2, -3 * le, 4 * le**2]])
        ids = [2 * e, 2 * e + 1, 2 * e + 2, 2 * e + 3]
        K[np.ix_(ids, ids)] += k
        KG[np.ix_(ids, ids)] += g
    fixed = {"fixed-free": [0, 1], "pinned-pinned": [0, ndof - 2], "fixed-pinned": [0, 1, ndof - 2],
             "fixed-fixed": [0, 1, ndof - 2, ndof - 1]}[bc]
    free = [i for i in range(ndof) if i not in fixed]
    Kr, Gr = K[np.ix_(free, free)], KG[np.ix_(free, free)]
    w = sla.eigh(Gr, Kr, eigvals_only=True)   # Gr x = mu Kr x, P = 1/mu
    mu = w.max()
    return 1.0 / mu if mu > 0 else math.inf


K_THEORY = {"fixed-free": 2.0, "pinned-pinned": 1.0, "fixed-pinned": 0.6992, "fixed-fixed": 0.5}


def column_analysis(solid, cfg, mat, up, sf_default, duration, notes):
    axis, s0, s1 = cfg["axis"], cfg["s0"], cfg["s1"]
    P = cfg["P"]
    sf = cfg.get("sf", sf_default)
    E, G = mat["E"], mat["G"]
    data = slice_member(solid, axis, s0, s1, cfg.get("step", 1.0))
    checks, diag = {}, {}
    empty = [d["s"] for d in data if not d["regs"]]
    if empty:
        checks["load_path"] = {"ok": False, "note": f"no material at s = {empty[0]:.2f}"}
        return checks, diag
    sv = np.array([d["s"] for d in data])
    wts = weights(sv, s0, s1)
    Imin = np.zeros(len(data))
    Amin, open_flag = math.inf, False
    for i, d in enumerate(data):
        regs = d["regs"]
        if len(regs) == 1:
            S = Smat(regs[0]["S"])
        else:
            S = sum(Smat(r["S"]) for r in regs)   # separate legs: no composite action (conservative)
        ev = np.linalg.eigvalsh(S)
        Imin[i] = ev[0]
        A = sum(r["A"] for r in regs)
        Amin = min(Amin, A)
        d["A"], d["Imin"], d["Ip"] = A, ev[0], ev.sum()
    # element EI: compliance-averaged over stations falling in each element
    ne = 80
    L = s1 - s0
    edges = np.linspace(s0, s1, ne + 1)
    EIe = np.zeros(ne)
    for e in range(ne):
        m = (sv >= edges[e]) & (sv < edges[e + 1])
        if not m.any():
            j = int(np.argmin(np.abs(sv - (edges[e] + edges[e + 1]) / 2)))
            EIe[e] = E * Imin[j]
        else:
            EIe[e] = wts[m].sum() / np.sum(wts[m] / (E * Imin[m]))
    bc = cfg["bc"]
    Pcr_th = buckling_fe(EIe, L, bc)
    from protocol import K_FACTORS
    Kd = K_FACTORS[bc]
    Pcr = Pcr_th * (K_THEORY[bc] / Kd) ** 2
    checks["euler_buckling"] = {"ok": Pcr >= sf * P, "value": round(Pcr, 2), "limit": round(sf * P, 2), "unit": "N",
                                "note": f"1-D FE buckling with measured EI_min(s), design K={Kd} ({bc})"}
    sig = P / Amin
    lim = allow_compression(mat, sf, duration)
    checks["axial_stress"] = {"ok": sig <= lim, "value": round(sig, 3), "limit": round(lim, 3), "unit": "MPa"}
    # torsional buckling P_T = G J / r0^2 at shaft stations (warping ignored: conservative)
    shaft = [i for i in range(len(data)) if cfg.get("shaft", [s0, s1])[0] <= sv[i] <= cfg.get("shaft", [s0, s1])[1]]
    pick = shaft[:: max(1, len(shaft) // 10)] if shaft else []
    PT = math.inf
    for i in pick:
        d = data[i]
        J = sum(prandtl([r["T"]])[0] for r in d["regs"])
        r0 = d["Ip"] / d["A"]
        PT = min(PT, G * J / r0)
        if J / max(d["Ip"], 1e-9) < 0.1:
            regs = d["regs"]
            A, c, S = composite(regs)
            pts = np.concatenate([r["T"] for r in regs]).reshape(-1, 2)
            mid = (pts.min(0) + pts.max(0)) / 2
            asym = abs(S[0, 1]) > 0.02 * (S[0, 0] + S[1, 1]) or np.linalg.norm(c - mid) > 0.05 * np.linalg.norm(pts.max(0) - pts.min(0))
            if asym:
                open_flag = True
    checks["torsional_buckling"] = {"ok": PT >= sf * P, "value": round(PT, 2) if PT < math.inf else None,
                                    "limit": round(sf * P, 2), "unit": "N", "note": "P_T = G J / r0^2 (Prandtl J)"}
    if open_flag:
        checks["open_section_validity"] = {"ok": False, "note": "open thin-walled asymmetric section: flexural-torsional "
                                           "buckling outside closed-form scope; FEA hook disabled -> conservative fail"}
    diag["Imin_min"] = round(float(Imin.min()), 2)
    diag["A_min"] = round(Amin, 2)
    diag["Pcr_theory_K"] = round(Pcr_th, 2)
    return checks, diag


# ------------------------------------------------------------------ tension members
def tension_analysis(solid, cfg, mat, up, sf_default, duration, notes):
    axis, s0, s1, P = cfg["axis"], cfg["s0"], cfg["s1"], cfg["P"]
    sf = cfg.get("sf", sf_default)
    data = slice_member(solid, axis, s0, s1, cfg.get("step", 0.5))
    checks, diag = {}, {}
    if any(not d["regs"] for d in data):
        checks["load_path"] = {"ok": False, "note": "member does not span the grips"}
        return checks, diag
    lim = allow_tension(mat, geom.unit(axis), up, sf, duration)
    k = geom.AX[axis]
    A = np.array([sum(r["A"] for r in d["regs"]) for d in data])
    sv = np.array([d["s"] for d in data])
    i = int(np.argmin(A))
    checks["net_section"] = {"ok": P / A[i] <= lim, "value": round(P / A[i], 3), "limit": round(lim, 3), "unit": "MPa",
                             "note": f"min area {A[i]:.2f} mm^2 at s={sv[i]:.2f}"}
    peak = P / A[i]
    note = "no stress raiser found"
    for h in find_bores(solid):
        if abs(h["d"][k]) > 0.1:
            continue
        sc = h["c"][k]
        if not (s0 <= sc <= s1):
            continue
        j = int(np.argmin(np.abs(sv - sc)))
        d = data[j]
        uv = geom.PERP[axis]
        hc = np.array([h["c"][uv[0]], h["c"][uv[1]]])
        hdir = np.array([h["d"][uv[0]], h["d"][uv[1]]])
        wdir = np.array([-hdir[1], hdir[0]])
        along = 0 if abs(wdir[0]) > abs(wdir[1]) else 1
        Tall = np.concatenate([r["T"] for r in d["regs"]])
        r = h["r"]
        cpos = hc[along]
        segs = _segments(Tall, hc[1 - along], along)
        strip = _hole_strip(segs, cpos)
        if strip is None:
            continue
        gap, lig_l, lig_r = strip
        cmin = min(lig_l, lig_r)
        # thickness along the hole axis next to the hole
        tsegs = _segments(Tall, cpos + r + max(cmin, 0.1) / 2, 1 - along)
        t = sum(b - a for a, b in tsegs)
        if cmin <= 0 or t <= 0:
            continue
        Deff = gap + 2 * cmin
        Kt = kt_hole_tension(gap / Deff)
        s_peak = Kt * P / ((Deff - gap) * t)
        diag.setdefault("holes", []).append({"d": round(2 * r, 3), "D_eff": round(Deff, 3), "t": round(t, 3), "Kt": round(Kt, 3),
                                             "sigma_peak": round(s_peak, 3)})
        if s_peak > peak:
            peak, note = s_peak, f"hole d={2*r:.2f}, D_eff={Deff:.2f}, t={t:.2f}, Kt={Kt:.2f}"
    # shoulder fillets / sharp steps: width change along the member
    if cfg.get("shoulders", False):
        sh = shoulder_peak(solid, data, axis, P, notes)
        diag["shoulders"] = sh
        for s in sh:
            if s["sigma_peak"] > peak:
                peak, note = s["sigma_peak"], f"shoulder D={s['D']:.2f} d={s['d']:.2f} r={s['r']:.2f} Kt={s['Kt']:.2f}"
    checks["peak_stress_kt"] = {"ok": peak <= lim, "value": round(peak, 3), "limit": round(lim, 3), "unit": "MPa", "note": note}
    return checks, diag


def shoulder_peak(solid, data, axis, P, notes):
    """Find width steps along a flat bar. The fillet radius is the smallest re-entrant radius of the outline
    between the narrow stretch and the full width, read on the mid-thickness section (geom.concave_radii), so
    arcs, splines, ellipses and fine polylines all count as the transition they draw. A sharp corner counts as
    r = 0.2 mm, about half the nozzle width. Using the smallest local radius in the stepped-bar chart is
    conservative for a transition that is gentler than a circular fillet."""
    k = geom.AX[axis]
    uv = geom.PERP[axis]
    sv = np.array([d["s"] for d in data])
    # width (u extent) and thickness (v extent) per station
    Ulo = np.array([min(r["lo"][0] for r in d["regs"]) for d in data])
    Uhi = np.array([max(r["hi"][0] for r in d["regs"]) for d in data])
    Vlo = np.array([min(r["lo"][1] for r in d["regs"]) for d in data])
    Vhi = np.array([max(r["hi"][1] for r in d["regs"]) for d in data])
    W, Th = Uhi - Ulo, Vhi - Vlo
    out = []
    Wmin = W.min()
    narrow = W < Wmin + 0.05
    if narrow.all():
        return out
    D = W.max()
    d = Wmin
    wide = W > D - 0.05
    idx_n = np.where(narrow)[0]
    jn = int(idx_n[len(idx_n) // 2])
    u_mid = (Ulo[jn] + Uhi[jn]) / 2
    v_mid = (Vlo[jn] + Vhi[jn]) / 2
    thick_axis = "xyz"[uv[1]]
    radii = geom.concave_radii(solid, thick_axis, v_mid)
    # each transition from wide to narrow region
    for side, j in (("low", idx_n.min()), ("high", idx_n.max())):
        if (side == "low" and j == 0) or (side == "high" and j == len(W) - 1):
            continue
        s_step = sv[j]
        if side == "low":
            w_idx = [i for i in range(j) if wide[i]]
            s_wide = sv[max(w_idx)] if w_idx else sv[0]
        else:
            w_idx = [i for i in range(j + 1, len(W)) if wide[i]]
            s_wide = sv[min(w_idx)] if w_idx else sv[-1]
        z0, z1 = min(s_step, s_wide) - 0.5, max(s_step, s_wide) + 0.5
        rs = [r for (p, r) in radii if z0 <= p[k] <= z1 and abs(p[uv[0]] - u_mid) >= d / 2 - 0.05]
        r = max(min(rs), 0.2) if rs else 0.2
        Kt = kt_shoulder_tension(D, d, r)
        t = Th[j]
        out.append({"D": round(D, 3), "d": round(d, 3), "r": round(r, 3), "Kt": round(Kt, 3),
                    "sigma_peak": round(Kt * P / (d * t), 3)})
    return out


# ------------------------------------------------------------------ joints (screw/pin bearing, tear-out, edge distance)
def joint_analysis(solid, j, hole_meas, mat, up, sf, duration):
    """hole_meas: measured hole {c (centre at mid-depth), dir (axis), d (actual diameter), t (length)}.
    j: {"P": N, "toward": unit vector from hole centre to the edge the fastener pushes toward}."""
    P = j["P"]
    tw = np.asarray(j["toward"], float)
    tw /= np.linalg.norm(tw)
    d, t, c = hole_meas["d"], hole_meas["t"], np.asarray(hole_meas["c"])
    checks = {}
    # edge distance: from the hole centre along `toward`, the far end of the material run beyond the hole
    hits = geom.ray_hits(solid, c, tw, 1000.0)
    hits = [h for h in hits if h > d / 2 - 0.2]
    e = hits[1] if len(hits) >= 2 and abs(hits[0] - d / 2) < 0.3 else (hits[0] if hits else 0.0)
    if len(hits) >= 2 and abs(hits[0] - d / 2) < 0.3:
        e = hits[1]
    else:
        e = hits[0] if hits else 0.0
    from protocol import MEAS_TOL, RULES
    checks[f"edge_distance:{j['hole']}"] = {"ok": e >= RULES["edge_min"] * d - MEAS_TOL, "value": round(e, 3),
                                            "limit": round(RULES["edge_min"] * d, 3), "unit": "mm"}
    kd = mat["k_sustained"] if duration == "sustained" else mat["k_short"]
    br = P / (d * t)
    br_lim = mat["sigma_br"] * kd / sf
    checks[f"bearing:{j['hole']}"] = {"ok": br <= br_lim, "value": round(br, 3), "limit": round(br_lim, 3), "unit": "MPa"}
    lc = max(e - d / 2, 1e-6)
    tau = P / (2 * lc * t)
    tau_lim = mat["shear_ratio"] * allow_tension(mat, tw, up, sf, duration)
    checks[f"tear_out:{j['hole']}"] = {"ok": tau <= tau_lim, "value": round(tau, 3), "limit": round(tau_lim, 3), "unit": "MPa"}
    if j.get("net_width_dir") is not None:
        wd = np.asarray(j["net_width_dir"], float)
        wd /= np.linalg.norm(wd)
        lig = 0.0
        for sgn in (1, -1):
            hh = [h for h in geom.ray_hits(solid, c, sgn * wd, 1000.0) if h > d / 2 - 0.2]
            if len(hh) >= 2 and abs(hh[0] - d / 2) < 0.3:
                lig += hh[1] - hh[0]
        sn = P / max(lig * t, 1e-9)
        lim = allow_tension(mat, tw, up, sf, duration)
        checks[f"net_tension:{j['hole']}"] = {"ok": sn <= lim, "value": round(sn, 3), "limit": round(lim, 3), "unit": "MPa"}
    return checks
