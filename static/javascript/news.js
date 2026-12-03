(function () {
  document.addEventListener('DOMContentLoaded', function () {
    const tabButtons = document.querySelectorAll('.news-tab-btn');
    const cards = document.querySelectorAll('.news-card');
    const featuredCard = document.getElementById('newsFeaturedCard');
    const emptyState = document.getElementById('newsEmptyState');

    const applyFilter = (category) => {
      tabButtons.forEach(btn => {
        btn.classList.toggle('active', btn.getAttribute('data-category') === category);
      });

      let visibleCount = 0;
      cards.forEach(card => {
        const cardCat = card.getAttribute('data-category');
        const show = category === 'all' || cardCat === category;
        card.style.display = show ? 'flex' : 'none';
        if (show) visibleCount++;
      });

      if (featuredCard) {
        const featCat = featuredCard.getAttribute('data-category');
        featuredCard.style.display = (category === 'all' || !featCat || featCat === category) ? 'flex' : 'none';
      }

      if (emptyState) {
        emptyState.style.display = visibleCount === 0 ? 'block' : 'none';
      }
    };

    tabButtons.forEach(btn => {
      btn.addEventListener('click', function () {
        applyFilter(btn.getAttribute('data-category') || 'all');
      });
    });
  });
})();
