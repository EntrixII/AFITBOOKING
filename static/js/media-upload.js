(function () {
    const input = document.getElementById("galleryFiles");
    const zone = document.getElementById("galleryDropzone");
    const preview = document.getElementById("galleryPreview");
    const summary = document.getElementById("gallerySummary");
    const coverInput = document.getElementById("coverFile");
    const coverPreview = document.getElementById("coverPreview");
    if (!input || !zone || !preview || !summary) return;

    let selected = [];
    const dtSupported = typeof DataTransfer !== "undefined";

    function syncInput() {
        if (!dtSupported) return;
        const transfer = new DataTransfer();
        selected.forEach(file => transfer.items.add(file));
        input.files = transfer.files;
    }

    function render() {
        preview.innerHTML = "";
        summary.textContent = selected.length
            ? selected.length + " file" + (selected.length === 1 ? "" : "s") + " selected"
            : "No new files selected yet.";
        selected.forEach((file, index) => {
            const card = document.createElement("div");
            card.className = "media-preview-card";
            const media = file.type.startsWith("video/") ? document.createElement("video") : document.createElement("img");
            const url = URL.createObjectURL(file);
            media.src = url;
            if (media.tagName === "VIDEO") { media.muted = true; media.controls = true; }
            media.onload = media.onloadedmetadata = () => URL.revokeObjectURL(url);
            const details = document.createElement("div");
            details.className = "media-preview-details";
            const name = document.createElement("span");
            name.textContent = file.name;
            const size = document.createElement("small");
            size.textContent = (file.size / (1024 * 1024)).toFixed(2) + " MB";
            details.append(name, size);
            const remove = document.createElement("button");
            remove.type = "button";
            remove.className = "media-preview-remove";
            remove.setAttribute("aria-label", "Remove " + file.name);
            remove.innerHTML = "&times;";
            remove.addEventListener("click", () => {
                selected.splice(index, 1);
                syncInput();
                render();
            });
            card.append(media, details, remove);
            preview.appendChild(card);
        });
    }

    function addFiles(files) {
        const incoming = Array.from(files || []).filter(file =>
            file.type.startsWith("image/") || file.type.startsWith("video/")
        );
        incoming.forEach(file => {
            if (!selected.some(existing => existing.name === file.name && existing.size === file.size && existing.lastModified === file.lastModified)) {
                selected.push(file);
            }
        });
        syncInput();
        render();
    }

    input.addEventListener("change", () => addFiles(input.files));
    zone.addEventListener("click", event => {
        if (event.target !== input) input.click();
    });
    zone.addEventListener("keydown", event => {
        if (event.key === "Enter" || event.key === " ") { event.preventDefault(); input.click(); }
    });
    ["dragenter", "dragover"].forEach(type => zone.addEventListener(type, event => {
        event.preventDefault(); zone.classList.add("is-dragging");
    }));
    ["dragleave", "drop"].forEach(type => zone.addEventListener(type, event => {
        event.preventDefault(); zone.classList.remove("is-dragging");
    }));
    zone.addEventListener("drop", event => addFiles(event.dataTransfer.files));

    if (coverInput && coverPreview) {
        coverInput.addEventListener("change", () => {
            coverPreview.innerHTML = "";
            const file = coverInput.files && coverInput.files[0];
            if (!file || !file.type.startsWith("image/")) return;
            const img = document.createElement("img");
            img.src = URL.createObjectURL(file);
            img.alt = "Selected cover photo preview";
            coverPreview.appendChild(img);
        });
    }
})();
