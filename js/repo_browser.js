export function addRepositoryPicker(container, source, { onFile, onFolder, originalUrl = "" } = {}) {
    // Capture the workflow URL once, before the user chooses a replacement.
    const workflowUrl = originalUrl;
    const filePath = (value) => {
        try {
            const url = new URL(value);
            if (!["huggingface.co", "hf-mirror.com"].includes(url.hostname)) return null;
            const parts = url.pathname.split("/").filter(Boolean).map(decodeURIComponent);
            if (!["resolve", "blob"].includes(parts[2]) || parts.length < 5) return null;
            return { repo: parts.slice(0, 2).join("/"), path: parts.slice(4).join("/") };
        } catch {
            return null;
        }
    };
    const browse = document.createElement("button");
    browse.type = "button";
    browse.textContent = "Browse repository";
    container.append(browse);
    browse.addEventListener("click", async () => {
        const dialog = document.createElement("dialog");
        Object.assign(dialog.style, {
            width: "min(750px, 90vw)", maxHeight: "82vh", overflow: "auto",
            background: "var(--comfy-menu-bg, #212121)", color: "var(--input-text, #eee)",
        });
        dialog.className = "hf-repository-picker";
        const toolbar = document.createElement("div");
        Object.assign(toolbar.style, { display: "flex", gap: "8px", flexWrap: "wrap", alignItems: "center" });
        const close = document.createElement("button");
        close.textContent = "关闭";
        close.onclick = () => dialog.close();
        const homepage = document.createElement("a");
        homepage.textContent = "打开仓库主页";
        homepage.target = "_blank";
        homepage.rel = "noopener noreferrer";
        Object.assign(homepage.style, {
            display: "inline-flex", padding: "4px 10px", borderRadius: "4px",
            background: "#25364a", color: "#b9d9ff", textDecoration: "none",
        });
        try {
            const url = new URL(source.value.trim());
            const repo = url.pathname.split("/").filter(Boolean).slice(0, 2);
            if (!["huggingface.co", "hf-mirror.com"].includes(url.hostname) || repo.length !== 2) throw new Error();
            homepage.href = "https://huggingface.co/" + repo.join("/");
        } catch {
            homepage.hidden = true;
        }
        toolbar.append(close, homepage);
        const status = document.createElement("p");
        status.textContent = "Loading repository…";
        dialog.append(toolbar, status);
        document.body.append(dialog);
        dialog.addEventListener("close", () => dialog.remove(), { once: true });
        dialog.showModal();
        try {
            const response = await fetch("/hf_downloader/repository", {
                method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ url: source.value.trim() }),
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.error);
            status.textContent = result.recommendation
                ? "Suggested by weight size and GPU 0 memory, with 4 GiB reserved. Actual runtime memory can be higher."
                : "Select a file or a folder. The current selection stays in place until you choose another.";
            const selected = filePath(source.value.trim());
            const workflow = filePath(workflowUrl);
            const badge = (label, current) => {
                const span = document.createElement("span");
                span.textContent = label;
                Object.assign(span.style, {
                    background: current ? "#183f63" : "#594016",
                    color: current ? "#b9e3ff" : "#ffe2a3",
                    padding: "3px 7px", borderRadius: "4px", fontWeight: "700", fontSize: "12px",
                    whiteSpace: "nowrap",
                });
                return span;
            };
            const legend = document.createElement("div");
            Object.assign(legend.style, { display: "flex", gap: "8px", marginBottom: "12px", flexWrap: "wrap" });
            legend.append(badge("当前选择模型", true));
            if (workflow) legend.append(badge("原工作流模型", false));
            dialog.append(legend);
            const levels = new Map([["", dialog]]);
            const button = (label, action) => {
                const element = document.createElement("button");
                element.textContent = label;
                element.type = "button";
                Object.assign(element.style, {
                    whiteSpace: "normal", overflowWrap: "anywhere", textAlign: "left",
                    maxWidth: "100%", height: "auto", minHeight: "28px",
                });
                element.onclick = () => { action(); dialog.close(); };
                return element;
            };
            const folder = (parts) => {
                const path = parts.join("/");
                if (levels.has(path)) return levels.get(path);
                const parent = folder(parts.slice(0, -1));
                const detail = document.createElement("details");
                const summary = document.createElement("summary");
                summary.textContent = parts.at(-1);
                detail.append(summary);
                if (onFolder) {
                    const url = result.tree + "/" + parts.map(encodeURIComponent).join("/");
                    detail.append(button("Use this folder", () => onFolder(url)));
                }
                parent.append(detail);
                levels.set(path, detail);
                return detail;
            };
            if (onFolder) dialog.append(button("Use whole repository", () => onFolder(result.tree)));
            for (const file of result.files) {
                const parts = file.path.split("/");
                const name = parts.pop();
                const row = document.createElement("div");
                const size = Number.isFinite(file.size) ? ` · ${(file.size / 1024**2).toFixed(1)} MiB` : "";
                const currentFile = filePath(file.url);
                const sameFile = (reference) => reference && currentFile &&
                    reference.repo === currentFile.repo && reference.path === currentFile.path;
                const isSelected = sameFile(selected);
                const isWorkflow = sameFile(workflow);
                const note = file.path === result.recommendation ? " · suggested" : "";
                const choice = onFile ? button(name + size + note, () => onFile(file)) : document.createElement("span");
                if (!onFile) choice.textContent = name + size + note;
                Object.assign(row.style, {
                    display: "flex", flexWrap: "wrap", gap: "6px", alignItems: "center",
                    margin: "4px 0", padding: "5px", borderRadius: "5px",
                });
                if (isSelected || isWorkflow) {
                    row.style.background = isSelected ? "#183f63" : "#594016";
                    choice.style.color = isSelected ? "#b9e3ff" : "#ffe2a3";
                    choice.style.background = "transparent";
                    choice.style.fontWeight = "700";
                    row.dataset.selection = isSelected ? "current" : "workflow";
                }
                row.append(choice);
                if (isSelected) row.append(badge("当前选择模型", true));
                if (isWorkflow) row.append(badge("原工作流模型", false));
                const parent = folder(parts);
                parent.append(row);
                if (isSelected || isWorkflow) {
                    let ancestor = parent;
                    while (ancestor && ancestor !== dialog) {
                        if (ancestor.tagName === "DETAILS") ancestor.open = true;
                        ancestor = ancestor.parentElement;
                    }
                }
            }
        } catch (error) {
            status.textContent = error.message;
        }
    });
}
