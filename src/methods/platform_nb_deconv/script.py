import anndata as ad
import numpy as np
import scipy.sparse as sp
from sklearn.cluster import MiniBatchKMeans
from sklearn.preprocessing import normalize

## VIASH START
par = {
    "input_single_cell": "resources_test/task_spatial_decomposition/cxg_mouse_pancreas_atlas/single_cell_ref.h5ad",
    "input_spatial_masked": "resources_test/task_spatial_decomposition/cxg_mouse_pancreas_atlas/spatial_masked.h5ad",
    "output": "output.h5ad",
    "max_genes": 3000,
    "n_outer_iters": 5,
    "n_inner_iters": 35,
    "seed": 0,
}
meta = {
    "name": "platform_nb_deconv",
}
## VIASH END


def _col_mean_var(X) -> tuple[np.ndarray, np.ndarray]:
    if sp.issparse(X):
        mu = np.asarray(X.mean(axis=0)).ravel().astype(np.float64)
        X2 = X.copy()
        X2.data = X2.data.astype(np.float64) ** 2
        ex2 = np.asarray(X2.mean(axis=0)).ravel().astype(np.float64)
        var = np.maximum(ex2 - mu ** 2, 0.0)
        return mu, var
    arr = np.asarray(X, dtype=np.float64)
    return arr.mean(axis=0), arr.var(axis=0)


def _solve_platform_nb_em(
    B_base: np.ndarray,
    Y: np.ndarray,
    alpha_spot: np.ndarray,
    n_outer_iters: int = 5,
    n_inner_iters: int = 35,
    platform_shrink: float = 0.06,
) -> np.ndarray:
    """Vectorized float32 BLAS SGEMM alternating NB Fisher-scoring EM for W and platform multipliers."""
    n_spots, _ = Y.shape
    M = B_base.shape[1]
    Y32 = np.ascontiguousarray(Y, dtype=np.float32)
    B0_32 = np.ascontiguousarray(B_base, dtype=np.float32)
    a32 = np.ascontiguousarray(alpha_spot, dtype=np.float32)[None, :]

    spot_tot = np.maximum(Y32.sum(axis=1, keepdims=True), 1.0)
    sig_tot = np.maximum(B0_32.sum(axis=0, keepdims=True), 1e-6)
    W = np.full((n_spots, M), 1.0 / M, dtype=np.float32) * (spot_tot / np.float32(np.mean(sig_tot)))
    g_scale = np.ones(B_base.shape[0], dtype=np.float64)

    y_bulk = Y.sum(axis=0).astype(np.float64)
    eps32 = np.float32(1e-8)
    for outer in range(n_outer_iters):
        B = np.ascontiguousarray(B0_32 * g_scale.astype(np.float32)[:, None])
        BT = np.ascontiguousarray(B.T)
        n_it = n_inner_iters if outer < n_outer_iters - 1 else (n_inner_iters + 20)
        for _ in range(n_it):
            Lam = np.maximum(W @ BT, eps32)
            denom_nb = np.float32(1.0) + Lam * a32
            num = (Y32 / (Lam * denom_nb)) @ B
            den = np.maximum((np.float32(1.0) / denom_nb) @ B, np.float32(1e-12))
            W *= num / den
            np.maximum(W, np.float32(1e-12), out=W)

        if outer < n_outer_iters - 1:
            lam_bulk = np.maximum((W @ B0_32.T).sum(axis=0, dtype=np.float64), 1e-8)
            raw_log_g = np.log((y_bulk + 8.0) / (lam_bulk + 8.0))
            raw_log_g -= float(np.median(raw_log_g))
            expr_ok = (y_bulk >= 20.0) & (lam_bulk >= 20.0)
            if np.sum(expr_ok) >= 25:
                obs_var = float(np.var(raw_log_g[expr_ok]))
                tau2 = max(obs_var - 0.015, 0.0)
                w_eb = tau2 / (tau2 + platform_shrink)
            else:
                w_eb = 0.0
            g_rel = y_bulk / (y_bulk + 15.0)
            log_g = np.clip(w_eb * g_rel * raw_log_g, -2.8, 2.8)
            g_scale = np.exp(log_g)
            g_scale /= float(np.exp(np.mean(np.log(g_scale))))
    return W.astype(np.float64)


def fit_platform_nb_deconv(
    X_ref,
    cell_types: np.ndarray,
    cell_type_names: list[str],
    X_spatial,
    max_genes: int = 3000,
    n_outer_iters: int = 5,
    n_inner_iters: int = 35,
    platform_shrink: float = 0.06,
    seed: int = 0,
) -> np.ndarray:
    ct_names = [str(c) for c in cell_type_names]
    K = len(ct_names)
    n_ref, G = X_ref.shape
    n_spots = X_spatial.shape[0]
    ct_arr = np.asarray(cell_types, dtype=str)

    X_ref_csr = X_ref.tocsr().astype(np.float32) if sp.issparse(X_ref) else sp.csr_matrix(X_ref, dtype=np.float32)
    X_sp_csr = X_spatial.tocsr().astype(np.float32) if sp.issparse(X_spatial) else sp.csr_matrix(X_spatial, dtype=np.float32)

    mu_kg = np.zeros((K, G), dtype=np.float64)
    var_kg = np.zeros((K, G), dtype=np.float64)
    n_k = np.zeros(K, dtype=np.int64)
    idx_by_k = []
    for k, cname in enumerate(ct_names):
        idx = np.where(ct_arr == cname)[0]
        idx_by_k.append(idx)
        n_k[k] = len(idx)
        if len(idx) > 0:
            mu_kg[k], var_kg[k] = _col_mean_var(X_ref_csr[idx])

    sp_sum = np.asarray(X_sp_csr.sum(axis=0)).ravel().astype(np.float64)
    ref_max = mu_kg.max(axis=0)
    valid_g = (sp_sum > 0.0) & (ref_max > 1e-6)
    valid_idx = np.where(valid_g)[0]

    mean_var_within = np.maximum((var_kg * np.maximum(n_k[:, None], 1)).sum(axis=0) / max(n_ref, 1), 1e-6)
    if len(valid_idx) <= max_genes:
        gene_idx = valid_idx
    else:
        log_mu = np.log1p(mu_kg)
        between_var = np.var(mu_kg, axis=0)
        f_score = np.where(valid_g, between_var / (mean_var_within + 0.05), -1.0)
        selected = set()
        per_k = max(50, min(250, max_genes // max(K, 1)))
        for k in range(K):
            if n_k[k] == 0:
                continue
            other = np.delete(log_mu, k, axis=0).mean(axis=0) if K > 1 else np.zeros(G)
            spec = np.where(
                valid_g,
                (log_mu[k] - other) * np.sqrt(np.maximum(mu_kg[k], 0.0) + 0.05) / np.sqrt(mean_var_within + 0.2),
                -1e9,
            )
            selected.update(np.argsort(-spec)[:per_k].tolist())
        if len(selected) < max_genes:
            for g_i in np.argsort(-f_score):
                if not valid_g[g_i]:
                    break
                selected.add(int(g_i))
                if len(selected) >= max_genes:
                    break
        gene_idx = np.array(sorted(selected), dtype=np.int64)

    ref_cell_umi = float(np.median(np.asarray(X_ref_csr[:, gene_idx].sum(axis=1)).ravel()))
    sp_umi = float(np.median(np.asarray(X_sp_csr[:, gene_idx].sum(axis=1)).ravel()))
    n_eff_cells = max(sp_umi / max(ref_cell_umi, 1.0), 10.0)

    mu_pool = np.maximum(mu_kg[:, gene_idx].mean(axis=0), 1e-5)
    var_pool = mean_var_within[gene_idx]
    alpha_cell = np.clip((var_pool - mu_pool) / (mu_pool ** 2 + 0.1), 0.0, 2.0)
    alpha_spot = np.clip(alpha_cell / n_eff_cells, 1e-4, 0.20).astype(np.float64)

    Y = np.maximum(X_sp_csr[:, gene_idx].toarray().astype(np.float64), 0.0)
    B_parent = np.maximum(mu_kg[:, gene_idx].T, 1e-8)

    W_parent = _solve_platform_nb_em(
        B_parent,
        Y,
        alpha_spot=alpha_spot,
        n_outer_iters=n_outer_iters,
        n_inner_iters=n_inner_iters,
        platform_shrink=platform_shrink,
    )
    P_parent = W_parent / np.maximum(W_parent.sum(axis=1, keepdims=True), 1e-12)

    if K >= 10 and n_ref >= 2000:
        sub_means = []
        sub_parent = []
        X_ref_sub = X_ref_csr[:, gene_idx]
        for k in range(K):
            idx = idx_by_k[k]
            if len(idx) >= 250:
                Xk_log = X_ref_sub[idx].copy()
                Xk_log.data = np.log1p(Xk_log.data)
                Xk_l2 = normalize(Xk_log, norm="l2", axis=1)
                cl = MiniBatchKMeans(
                    n_clusters=2, random_state=seed + k, batch_size=min(1024, len(idx)), n_init=3
                ).fit_predict(Xk_l2)
                if (cl == 0).sum() >= 30 and (cl == 1).sum() >= 30:
                    for c in (0, 1):
                        mc, _ = _col_mean_var(X_ref_sub[idx[cl == c]])
                        sub_means.append(np.maximum(mc, 1e-8))
                        sub_parent.append(k)
                    continue
            sub_means.append(np.maximum(mu_kg[k, gene_idx], 1e-8))
            sub_parent.append(k)

        if len(sub_means) > K:
            B_sub = np.vstack(sub_means).T
            W_sub = _solve_platform_nb_em(
                B_sub,
                Y,
                alpha_spot=alpha_spot,
                n_outer_iters=n_outer_iters,
                n_inner_iters=n_inner_iters,
                platform_shrink=platform_shrink,
            )
            W_agg = np.zeros((n_spots, K), dtype=np.float64)
            for m, p_k in enumerate(sub_parent):
                W_agg[:, p_k] += W_sub[:, m]
            P_sub = W_agg / np.maximum(W_agg.sum(axis=1, keepdims=True), 1e-12)
            P = 0.5 * P_parent + 0.5 * P_sub
        else:
            P = P_parent
    else:
        P = P_parent

    P = np.where(P < 1e-5, 0.0, P)
    P = P + 1e-8
    P /= P.sum(axis=1, keepdims=True)
    return P.astype(np.float64)


print("Reading input files", flush=True)
input_single_cell = ad.read_h5ad(par["input_single_cell"])
input_spatial = ad.read_h5ad(par["input_spatial_masked"])

# Align shared genes if ordering differs
if not input_single_cell.var_names.equals(input_spatial.var_names):
    common_vars = input_spatial.var_names.intersection(input_single_cell.var_names)
    X_ref_in = input_single_cell[:, common_vars].layers["counts"]
    X_sp_in = input_spatial[:, common_vars].layers["counts"]
else:
    X_ref_in = input_single_cell.layers["counts"]
    X_sp_in = input_spatial.layers["counts"]

ct_names = [str(c) for c in input_spatial.uns["cell_type_names"]]
print(f"Run PlatformNB-Deconv on ref={X_ref_in.shape}, spatial={X_sp_in.shape}, K={len(ct_names)}", flush=True)

proportions_pred = fit_platform_nb_deconv(
    X_ref=X_ref_in,
    cell_types=input_single_cell.obs["cell_type"].astype(str).to_numpy(),
    cell_type_names=ct_names,
    X_spatial=X_sp_in,
    max_genes=int(par["max_genes"]),
    n_outer_iters=int(par["n_outer_iters"]),
    n_inner_iters=int(par["n_inner_iters"]),
    seed=int(par["seed"]),
)

print("Write output AnnData to file", flush=True)
output = ad.AnnData(
    obs=input_spatial.obs[[]],
    var=input_spatial.var[[]],
    uns={
        "cell_type_names": input_spatial.uns["cell_type_names"],
        "dataset_id": input_spatial.uns["dataset_id"],
        "method_id": meta["name"],
    },
    obsm={
        "spatial": input_spatial.obsm["spatial"],
        "proportions_pred": proportions_pred,
    },
    layers={
        "counts": input_spatial.layers["counts"],
    },
)
output.write_h5ad(par["output"], compression="gzip")
