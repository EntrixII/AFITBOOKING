// Live camera selfie for vendor sign-up.
(() => {
    const video = document.getElementById('face-video');
    const preview = document.getElementById('face-preview');
    const field = document.getElementById('selfie');
    const btn = document.getElementById('face-btn');
    const label = btn.querySelector('span');
    const msg = document.getElementById('face-msg');
    let stream = null;

    const stop = () => {
        if (stream) stream.getTracks().forEach(t => t.stop());
        stream = null;
    };

    btn.addEventListener('click', async () => {
        if (!stream) {                      // open (or reopen) the camera
            try {
                stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: 'user' } });
                video.srcObject = stream;
                await video.play();
            } catch (e) {
                stop();
                msg.textContent = 'We could not open your camera. Allow camera access and try again.';
                return;
            }
            field.value = '';
            preview.hidden = true;
            video.hidden = false;
            label.textContent = 'Take photo';
            msg.textContent = 'Face the camera in good light. Remove glasses or a cap.';
            return;
        }
        if (!video.videoWidth) return;
        const canvas = document.createElement('canvas');
        canvas.width = 640;
        canvas.height = Math.round(640 * video.videoHeight / video.videoWidth);
        canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
        field.value = preview.src = canvas.toDataURL('image/jpeg', 0.85);
        stop();
        video.hidden = true;
        preview.hidden = false;
        label.textContent = 'Retake photo';
        msg.textContent = 'Photo captured.';
    });

    btn.form.addEventListener('submit', e => {
        if (!field.value) {
            e.preventDefault();
            msg.textContent = 'Take your photo before you continue.';
        }
    });
})();
