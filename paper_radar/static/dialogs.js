/* Accessible in-page dialogs for confirmations, text input and clipboard fallback. */
(function (root) {
  'use strict';
  if (root.PRDialogs) return;

  var queue = Promise.resolve();
  var dialog, titleNode, messageNode, inputNode, hintNode;
  var confirmButton, cancelButton, copyButton;
  var activeResolver = null;
  var activeCancelValue = false;

  function element(tag, className, parent) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (parent) parent.appendChild(node);
    return node;
  }

  function ensureDialog() {
    if (dialog) return;
    dialog = document.createElement('dialog');
    dialog.className = 'pr-dialog';
    dialog.setAttribute('aria-modal', 'true');
    dialog.setAttribute('aria-labelledby', 'prDialogTitle');
    dialog.setAttribute('aria-describedby', 'prDialogMessage');

    var panel = element('section', 'pr-dialog-panel', dialog);
    var head = element('div', 'pr-dialog-head', panel);
    titleNode = element('h2', '', head);
    titleNode.id = 'prDialogTitle';
    messageNode = element('p', 'pr-dialog-message', panel);
    messageNode.id = 'prDialogMessage';
    inputNode = element('input', 'pr-dialog-input', panel);
    inputNode.type = 'text';
    inputNode.autocomplete = 'off';
    inputNode.hidden = true;
    hintNode = element('p', 'pr-dialog-hint', panel);
    hintNode.hidden = true;
    var actions = element('div', 'pr-dialog-actions', panel);
    cancelButton = element('button', 'pr-dialog-button secondary', actions);
    cancelButton.type = 'button';
    confirmButton = element('button', 'pr-dialog-button primary', actions);
    confirmButton.type = 'button';
    copyButton = element('button', 'pr-dialog-button primary', actions);
    copyButton.type = 'button';

    cancelButton.addEventListener('click', function () {
      finish(activeCancelValue);
    });
    confirmButton.addEventListener('click', function () {
      if (dialog.dataset.mode === 'prompt') finish(inputNode.value);
      else finish(true);
    });
    inputNode.addEventListener('keydown', function (event) {
      if (event.key === 'Enter' && dialog.dataset.mode === 'prompt') {
        event.preventDefault();
        finish(inputNode.value);
      }
    });
    copyButton.addEventListener('click', async function () {
      try {
        await navigator.clipboard.writeText(inputNode.value);
        finish(true);
      } catch (error) {
        inputNode.focus();
        inputNode.select();
        hintNode.textContent = '浏览器未授予剪贴板权限。文本已选中，请按 Ctrl+C 或 Command+C 复制。';
        hintNode.hidden = false;
      }
    });
    dialog.addEventListener('cancel', function (event) {
      event.preventDefault();
      finish(activeCancelValue);
    });
    dialog.addEventListener('click', function (event) {
      if (event.target === dialog) finish(activeCancelValue);
    });
    dialog.addEventListener('close', function () {
      if (activeResolver) {
        var resolve = activeResolver;
        activeResolver = null;
        resolve(activeCancelValue);
      }
    });
    document.body.appendChild(dialog);
  }

  function finish(value) {
    if (!activeResolver) return;
    var resolve = activeResolver;
    activeResolver = null;
    if (dialog && dialog.open) dialog.close();
    resolve(value);
  }

  function open(options) {
    var task = function () {
      return new Promise(function (resolve, reject) {
        ensureDialog();
        activeResolver = resolve;
        activeCancelValue = options.cancelValue;
        dialog.dataset.mode = options.mode;
        titleNode.textContent = options.title || '请确认';
        messageNode.textContent = options.message || '';
        messageNode.hidden = !options.message;
        inputNode.hidden = !options.input;
        inputNode.readOnly = options.mode === 'copy';
        inputNode.value = options.input ? String(options.value == null ? '' : options.value) : '';
        inputNode.placeholder = options.placeholder || '';
        hintNode.textContent = options.hint || '';
        hintNode.hidden = !options.hint;
        cancelButton.hidden = options.mode === 'alert';
        cancelButton.textContent = options.cancelText || '取消';
        confirmButton.hidden = options.mode === 'copy';
        confirmButton.textContent = options.confirmText || (options.mode === 'alert' ? '知道了' : '确认');
        copyButton.hidden = options.mode !== 'copy';
        copyButton.textContent = options.copyText || '复制';
        try {
          dialog.showModal();
          if (options.input) {
            inputNode.focus();
            if (options.mode === 'copy') inputNode.select();
          } else if (options.mode === 'alert') {
            confirmButton.focus();
          } else {
            cancelButton.focus();
          }
        } catch (error) {
          activeResolver = null;
          reject(error);
        }
      });
    };
    var result = queue.then(task, task);
    queue = result.then(function () {}, function () {});
    return result;
  }

  function confirm(message, options) {
    options = options || {};
    return open({
      mode: 'confirm',
      title: options.title || '请确认',
      message: message,
      confirmText: options.confirmText || '继续',
      cancelText: options.cancelText || '取消',
      cancelValue: false
    });
  }

  function alert(message, options) {
    options = options || {};
    return open({
      mode: 'alert',
      title: options.title || '提示',
      message: message,
      confirmText: options.confirmText || '知道了',
      cancelValue: undefined
    });
  }

  function prompt(message, value, options) {
    options = options || {};
    return open({
      mode: 'prompt',
      title: options.title || '输入内容',
      message: message,
      value: value == null ? '' : value,
      placeholder: options.placeholder || '',
      confirmText: options.confirmText || '保存',
      cancelText: options.cancelText || '取消',
      cancelValue: null,
      input: true
    });
  }

  function copyText(value, options) {
    options = options || {};
    return open({
      mode: 'copy',
      title: options.title || '复制文本',
      message: options.message || '复制下方内容。',
      value: value,
      copyText: options.copyText || '复制',
      cancelText: '关闭',
      cancelValue: false,
      input: true
    });
  }

  root.PRDialogs = { confirm: confirm, alert: alert, prompt: prompt, copyText: copyText };
})(window);
