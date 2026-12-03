/*!
 * Banner video size check (#1468) — vanilla JS, admin only.
 *
 * A banner video upload must arrive within the server's request time limit,
 * so the server refuses files over a ceiling (250 MB). Without this script an
 * editor would only learn that after the whole file had been sent. This checks
 * the chosen file's size in the browser, before the upload starts:
 *
 *   - on `change`, an oversized file gets an error message beside the field
 *     (role="alert", so screen readers announce it) and the input is marked
 *     aria-invalid;
 *   - on `submit`, the form is stopped and focus moves to the first oversized
 *     field.
 *
 * It applies to every file input carrying `data-max-upload-bytes` (set by
 * BannerAdminForm), including inline banner rows added later on the project
 * page, because both listeners are delegated from `document`. The server
 * checks again; this is only a convenience.
 */
(function () {
  'use strict';

  var SELECTOR = 'input[type="file"][data-max-upload-bytes]';

  function formatMB(bytes) {
    return (bytes / 1000000).toFixed(1) + ' MB';
  }

  /** Returns the oversized File chosen in `input`, or null. */
  function oversizedFile(input) {
    var max = parseInt(input.getAttribute('data-max-upload-bytes'), 10);
    if (!max || !input.files || input.files.length === 0) {
      return null;
    }
    var file = input.files[0];
    return file.size > max ? file : null;
  }

  /** The input's error element; created only when `create` is true. */
  function errorElementFor(input, create) {
    var id = input.id ? input.id + '-size-error' : '';
    var el = id ? document.getElementById(id) : null;
    if (!el && create) {
      el = document.createElement('p');
      if (id) {
        el.id = id;
      }
      el.className = 'errornote banner-video-size-error';
      el.setAttribute('role', 'alert');
      input.insertAdjacentElement('afterend', el);
    }
    return el;
  }

  /** Shows or clears the size error for one input; returns true if oversized. */
  function check(input) {
    var file = oversizedFile(input);
    var el = errorElementFor(input, !!file);
    if (file) {
      var max = parseInt(input.getAttribute('data-max-upload-bytes'), 10);
      el.textContent = 'This file is ' + formatMB(file.size) +
        '; a banner video upload can be at most ' + formatMB(max) +
        '. Trim or compress it and choose it again.';
      el.hidden = false;
      input.setAttribute('aria-invalid', 'true');
      if (el.id) {
        setDescribedBy(input, el.id, true);
      }
      return true;
    }
    if (el) {
      el.textContent = '';
      el.hidden = true;
      if (el.id) {
        setDescribedBy(input, el.id, false);
      }
    }
    input.removeAttribute('aria-invalid');
    return false;
  }

  /**
   * Adds or removes one id in the input's aria-describedby, keeping the ids
   * already there (Django links the help text that way).
   */
  function setDescribedBy(input, id, present) {
    var ids = (input.getAttribute('aria-describedby') || '').split(/\s+/).filter(function (t) {
      return t && t !== id;
    });
    if (present) {
      ids.push(id);
    }
    if (ids.length) {
      input.setAttribute('aria-describedby', ids.join(' '));
    } else {
      input.removeAttribute('aria-describedby');
    }
  }

  document.addEventListener('change', function (event) {
    if (event.target.matches && event.target.matches(SELECTOR)) {
      check(event.target);
    }
  });

  document.addEventListener('submit', function (event) {
    var inputs = event.target.querySelectorAll ? event.target.querySelectorAll(SELECTOR) : [];
    var firstBad = null;
    Array.prototype.forEach.call(inputs, function (input) {
      if (check(input) && !firstBad) {
        firstBad = input;
      }
    });
    if (firstBad) {
      event.preventDefault();
      firstBad.focus();
    }
  }, true);
})();
