(function () {
  const modal = document.querySelector('.team-bio-modal');
  const modalTitle = modal.querySelector('#team-bio-modal-title');
  const modalText = modal.querySelector('.team-bio-modal__text');
  const modalPortrait = modal.querySelector('.team-bio-modal__portrait');
  const closeButtons = modal.querySelectorAll('[data-close-modal]');
  let previousFocus = null;

  function closeModal() {
    modal.hidden = true;
    document.body.style.overflow = '';
    if (previousFocus) {
      previousFocus.focus();
    }
  }

  function openModal(card, bio) {
    previousFocus = document.activeElement;
    modalTitle.textContent = card.querySelector('h3').textContent;
    modalText.textContent = bio.textContent.trim();
    const portrait = card.querySelector('.team-portrait');
    modalPortrait.hidden = false;
    if (portrait) {
      modalPortrait.src = portrait.src;
      modalPortrait.alt = portrait.alt;
    }
    modal.hidden = false;
    document.body.style.overflow = 'hidden';
    modal.querySelector('.see-less-button').focus();
  }

  const aboutExpand = document.querySelector('.about-expand-button');
  const aboutBio = document.querySelector('[data-full-about]');
  if (aboutExpand && aboutBio) {
    const fullAboutText = aboutBio.textContent.trim();
    const halfIdx = Math.floor(fullAboutText.length * 0.5);
    const cutIdx = fullAboutText.lastIndexOf(' ', halfIdx);
    aboutBio.textContent = (cutIdx > 0 ? fullAboutText.slice(0, cutIdx) : fullAboutText.slice(0, halfIdx)) + '...';

    aboutExpand.addEventListener('click', () => {
      previousFocus = document.activeElement;
      modalTitle.textContent = 'About us';
      modalText.textContent = fullAboutText;
      modalPortrait.hidden = false;
      modalPortrait.src = '/static/logo.png';
      modalPortrait.alt = 'Sacred Heart Emblem';
      modal.hidden = false;
      document.body.style.overflow = 'hidden';
      modal.querySelector('.see-less-button').focus();
    });
  }

  document.querySelectorAll('.team-card').forEach((card) => {
    const bio = card.querySelector('[data-full-bio]');
    const seeMore = card.querySelector('.see-more-button');
    if (!bio || !seeMore) {
      return;
    }

    requestAnimationFrame(() => {
      seeMore.hidden = bio.scrollHeight <= bio.clientHeight;
    });

    seeMore.addEventListener('click', () => openModal(card, bio));
  });

  closeButtons.forEach((button) => button.addEventListener('click', closeModal));

  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && !modal.hidden) {
      closeModal();
    }
  });

  window.addEventListener('resize', () => {
    document.querySelectorAll('.team-card').forEach((card) => {
      const bio = card.querySelector('[data-full-bio]');
      const seeMore = card.querySelector('.see-more-button');
      if (bio && seeMore) {
        seeMore.hidden = bio.scrollHeight <= bio.clientHeight;
      }
    });
  });
})();
