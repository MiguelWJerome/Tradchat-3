// UI for the welcome page: login popup, loading overlay, and the image.

function showLoadingOverlay() {
  var loadingOverlay = document.getElementById("loading-overlay");
  loadingOverlay.style.display = "flex";
}

function hideLoadingOverlay() {
  var loadingOverlay = document.getElementById("loading-overlay");
  loadingOverlay.style.display = "none";
}

function closeLoginModal() {
  var modalOverlay = document.getElementById("login-modal-overlay");
  var homePage = document.getElementById("home-page");

  modalOverlay.classList.add("login-modal-overlay-hidden");
  homePage.classList.remove("home-page-blurred");

  setTimeout(function() {
    modalOverlay.style.display = "none";
  }, 500);
}

function openLoginModal() {
  var modalOverlay = document.getElementById("login-modal-overlay");
  var homePage = document.getElementById("home-page");

  modalOverlay.style.display = "flex";
  modalOverlay.classList.remove("login-modal-overlay-hidden");
  homePage.classList.add("home-page-blurred");
}

function switchToSignupModal() {
  window.location.href = "/signup/";
}

function togglePasswordVisibility(inputId, button) {
  const passwordInput = document.getElementById(inputId);

  if (passwordInput.type === "password") {
    passwordInput.type = "text";
    button.textContent = "👁";
  } else {
    passwordInput.type = "password";
    button.textContent = "👁";
  }
}

document.addEventListener("DOMContentLoaded", function() {
  var Art = document.querySelector(".welcome-art");
  if (Art) {
    function showArt() {
      Art.classList.add("is-loaded");
    }
    if (Art.complete && Art.naturalWidth > 0) {
      showArt();
    } else {
      Art.addEventListener("load", showArt);
    }
  }

  // Automatically open the login modal when the Welcome page loads
  openLoginModal();

  const loginForm = document.getElementById("login-form");
  if (loginForm) {
    loginForm.addEventListener("submit", function(e) {
      e.preventDefault();
      const loginButton = document.querySelector(".login-modal-submit-button");
      if (loginButton) {
        loginButton.click();
      }
    });
  }
});