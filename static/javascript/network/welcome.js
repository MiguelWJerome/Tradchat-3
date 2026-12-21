cl = io()

cl.connect('http://'+document.domain+':'+location.port)

// Detect login loop - clear credentials if we've tried logging in multiple times recently
if (sessionStorage['login_attempts'] && parseInt(sessionStorage['login_attempts']) > 2) {
    localStorage.removeItem('username');
    localStorage.removeItem('password');
    sessionStorage.removeItem('login_attempts');
}

if (typeof(localStorage['username']) !== 'undefined' && typeof(localStorage['password']) !== 'undefined') {
    sessionStorage['login_attempts'] = (parseInt(sessionStorage['login_attempts'] || 0) + 1).toString();
    cl.send(JSON.stringify(['Secret Log In', {username: localStorage['username'], password: localStorage['password']}]));
}

function recv(message) {
    msg = eval(message)
    
    if (msg[0] === 'Log In Results') {
        hideLoadingOverlay()
        if (msg[2] === 'Success') {
            localStorage['username'] = msg[1]
            localStorage['password'] = msg[3]
            sessionStorage.removeItem('login_attempts'); // Clear loop counter on success
            form('/computer-log-into-server/', {'username': localStorage['username'], 'password': localStorage['password']}, 'post')
        }
        else if (msg[2] === 'Wrong Username')
        {
            Alert('Wrong Username')
        }
        else if (msg[2] === 'Wrong Password')
        {
            Alert('Wrong Password')
        }
    }
}

function loginPressed() {
    let username = document.getElementById('username-input');
    let password = document.getElementById('password-input');
    
    // Check if all fields are filled
    if (username.value === '' || password.value === '') {
        // Trigger form validation by clicking the form
        let loginForm = document.getElementById('login-submit');
        loginForm.click();

        return; // Don't send Socket.IO data if validation fails
    }
    
    // Send login data to server
    cl.send(JSON.stringify(['Log In', {username: username.value, password: password.value}]));
    closeLoginModal()
    username.value = '';
    password.value = '';
    showLoadingOverlay()
}

cl.on('message', recv)