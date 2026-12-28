/* Progressive preview only; the server recalculates and validates every quantity. */
(() => {
  const form = document.querySelector('#operation-form');
  if (!form) return;
  const scope = document.querySelector('#id_inventory_scope');
  const searchScope = document.querySelector('#reference-search input[name="inventory_scope"]');
  if (scope && searchScope) {
    const prepare = document.querySelector('#prepare-full');
    const area = document.querySelector('#inventory-area');
    const results = document.querySelector('#reference-results');
    const updateScope = () => {
      const byReference = scope.value !== 'full' && scope.value !== 'location';
      searchScope.value = scope.value;
      prepare.hidden = byReference;
      searchScope.form.hidden = !byReference;
      results.hidden = !byReference;
      area.hidden = scope.value !== 'location';
      area.querySelectorAll('select').forEach(field => { field.disabled = area.hidden; });
    };
    scope.addEventListener('change', updateScope);
    updateScope();
  }
  document.querySelectorAll('.operation-line').forEach(line => {
    const boxes = line.querySelector('input[name$="-boxes"]');
    const units = line.querySelector('input[name$="-units"]');
    const update = () => {
      const capacity = line.dataset.capacity === '' ? null : Number(line.dataset.capacity);
      const stock = Number(line.dataset.stock);
      let total = null;
      if (boxes.value !== '' || units.value !== '') {
        const b = boxes.value === '' ? 0 : Number(boxes.value);
        const u = units.value === '' ? 0 : Number(units.value);
        if (Number.isInteger(b) && Number.isInteger(u) && b >= 0 && u >= 0 && (!b || capacity)) total = b * (capacity || 0) + u;
      }
      const difference = total === null ? null : form.dataset.kind === 'inventory' ? total - stock : total * (form.dataset.kind === 'exit' ? -1 : 1);
      const after = difference === null ? null : stock + difference;
      const equivalent = after !== null && after >= 0 && capacity ? ` (${Math.floor(after / capacity)} cx + ${after % capacity} un.)` : '';
      line.querySelector('.line-total').textContent = total === null ? '—' : total;
      line.querySelector('.line-after').textContent = after === null ? '—' : after < 0 ? 'Stock insuficiente' : `${after} garrafas${equivalent}`;
      const differenceOutput = line.querySelector('.line-difference');
      differenceOutput.textContent = difference === null ? '—' : (difference > 0 ? '+' : '') + difference;
      if (form.dataset.kind === 'inventory') {
        differenceOutput.classList.toggle('chip', difference !== null);
        differenceOutput.classList.toggle('warn', difference !== null && difference !== 0);
      }
      const equivalentDifference = line.querySelector('.line-difference-equivalent');
      if (equivalentDifference) {
        const absolute = Math.abs(difference);
        const whole = capacity ? Math.floor(absolute / capacity) : 0;
        const loose = capacity ? absolute % capacity : 0;
        equivalentDifference.textContent = difference !== null && capacity
          ? (difference < 0 && whole === 0
              ? `(−${loose} un.)`
              : `(${difference < 0 ? '−' : ''}${whole} cx + ${loose} un.)`)
          : '';
      }
    };
    boxes.addEventListener('input', update);
    units.addEventListener('input', update);
    update();
  });
})();
