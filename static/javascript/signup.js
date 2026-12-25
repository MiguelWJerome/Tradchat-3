document.addEventListener('DOMContentLoaded', () => {
  const form = document.getElementById('signup-form');
  const genderPills = document.querySelectorAll('#gender-pills .choice-pill');
  const genderInput = document.getElementById('gender-input');
  const groupPills = document.querySelectorAll('#group-pills .choice-pill');
  const groupInput = document.getElementById('group-input');
  const otherWrap = document.getElementById('other-group-wrap');
  const otherInput = document.getElementById('other-group-input');
  const passwordInput = document.getElementById('password');
  const togglePasswordBtn = document.getElementById('toggle-password-btn');
  const errorBox = document.getElementById('signup-error');
  const submitBtn = document.getElementById('signup-submit-btn');

  function showError(msg) {
    errorBox.textContent = msg;
    errorBox.hidden = false;
  }

  function clearError() {
    errorBox.textContent = '';
    errorBox.hidden = true;
  }

  // Gender pill selection
  genderPills.forEach((pill) => {
    pill.addEventListener('click', () => {
      genderPills.forEach((p) => {
        p.classList.remove('active');
        p.setAttribute('aria-pressed', 'false');
      });
      pill.classList.add('active');
      pill.setAttribute('aria-pressed', 'true');
      genderInput.value = pill.dataset.gender || '';
      clearError();
    });
  });

  // Community group chip selection
  groupPills.forEach((pill) => {
    const baseLabel = pill.dataset.group || pill.textContent.trim();
    pill.addEventListener('click', () => {
      groupPills.forEach((p) => {
        p.classList.remove('active');
        p.setAttribute('aria-pressed', 'false');
        p.textContent = p.dataset.group || p.textContent.replace(/^✓\s*/, '');
      });
      pill.classList.add('active');
      pill.setAttribute('aria-pressed', 'true');
      pill.textContent = `✓ ${baseLabel}`;
      groupInput.value = baseLabel;

      if (baseLabel === 'Other') {
        otherWrap.hidden = false;
        otherInput.focus();
      } else {
        otherWrap.hidden = true;
        otherInput.value = '';
      }
      clearError();
    });
  });

  // Password show/hide toggle
  if (togglePasswordBtn && passwordInput) {
    togglePasswordBtn.addEventListener('click', () => {
      const isHidden = passwordInput.type === 'password';
      passwordInput.type = isHidden ? 'text' : 'password';
      togglePasswordBtn.setAttribute('aria-label', isHidden ? 'Hide password' : 'Show password');
    });
  }

  // Form submission
  if (form) {
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      clearError();

      const payload = {
        first_name: document.getElementById('first-name').value.trim(),
        last_name: document.getElementById('last-name').value.trim(),
        email: document.getElementById('email').value.trim(),
        dob: document.getElementById('dob').value.trim(),
        username: document.getElementById('username').value.trim(),
        password: passwordInput.value,
        gender: genderInput.value,
        community_group: groupInput.value,
        other_group: otherInput.value.trim(),
      };

      if (!payload.first_name || !payload.last_name || !payload.email || !payload.dob || !payload.username || !payload.password) {
        showError('Please fill in all required account fields.');
        return;
      }
      if (!payload.gender) {
        showError('Please select Male or Female.');
        return;
      }
      if (!payload.community_group) {
        showError('Please select which group you are from.');
        return;
      }
      if (payload.community_group === 'Other' && !payload.other_group) {
        showError('Please specify your group or parish.');
        otherInput.focus();
        return;
      }

      submitBtn.disabled = true;
      const originalText = submitBtn.textContent;
      submitBtn.textContent = 'Creating account...';

      try {
        const resp = await fetch('/api/signup/', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || data.status !== 'success') {
          showError(data.message || 'Could not create account. Please try again.');
          submitBtn.disabled = false;
          submitBtn.textContent = originalText;
          return;
        }
        if (data.username && data.password_token) {
          localStorage.setItem('username', data.username);
          localStorage.setItem('password', data.password_token);
          sessionStorage.removeItem('login_attempts');
        }
        window.location.href = data.redirect || '/home/';
      } catch (err) {
        showError('Network error while creating account.');
        submitBtn.disabled = false;
        submitBtn.textContent = originalText;
      }
    });
  }
});
