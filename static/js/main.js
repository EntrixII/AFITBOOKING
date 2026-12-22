// AFIT · main.js

document.addEventListener('DOMContentLoaded', () => {
    // Auto-hide flash messages after 4s
    document.querySelectorAll('.flash').forEach(el => {
        setTimeout(() => {
            el.style.transition = 'opacity .4s';
            el.style.opacity = '0';
            setTimeout(() => el.remove(), 400);
        }, 4000);
    });

    // Live preview of image_url in the add form
    const imgInput = document.querySelector('input[name="image_url"]');
    if (imgInput) {
        const preview = document.createElement('div');
        preview.className = 'img-preview';
        imgInput.parentElement.appendChild(preview);

        const update = () => {
            preview.innerHTML = imgInput.value
                ? `<img src="${imgInput.value}" alt="preview" onerror="this.style.display='none'">`
                : '';
        };
        imgInput.addEventListener('input', update);
        update();
    }
});