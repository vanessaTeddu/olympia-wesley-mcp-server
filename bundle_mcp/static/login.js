const password = document.querySelector('#portal-password');
const toggle = document.querySelector('.password-toggle');

if (password && toggle) {
  toggle.addEventListener('click', () => {
    const reveal = password.type === 'password';
    password.type = reveal ? 'text' : 'password';
    toggle.textContent = reveal ? 'Hide' : 'Show';
    toggle.setAttribute('aria-label', reveal ? 'Hide password' : 'Show password');
  });
  toggle.hidden = false;
}
