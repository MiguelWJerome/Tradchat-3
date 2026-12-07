document.addEventListener('DOMContentLoaded', function () {
  const friendBtn = document.getElementById('friend-btn');
  if (!friendBtn) return;

  friendBtn.addEventListener('click', async function () {
    const targetUsername = friendBtn.getAttribute('data-profile-username');
    if (!targetUsername || friendBtn.disabled) return;

    friendBtn.disabled = true;
    const prevText = friendBtn.textContent;
    friendBtn.textContent = 'Updating...';

    try {
      const res = await fetch('/api/friends/toggle/', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ friend_username: targetUsername })
      });
      const data = await res.json();
      if (res.ok && data.status === 'success') {
        friendBtn.textContent = data.is_friend ? 'Unfriend' : 'Add Friend';
      } else {
        friendBtn.textContent = prevText;
        if (typeof Alert === 'function') {
          Alert(data.message || 'Could not update friend status.');
        } else {
          alert(data.message || 'Could not update friend status.');
        }
      }
    } catch (err) {
      friendBtn.textContent = prevText;
      if (typeof Alert === 'function') {
        Alert('Network error while updating friend status.');
      } else {
        alert('Network error while updating friend status.');
      }
    } finally {
      friendBtn.disabled = false;
    }
  });
});
