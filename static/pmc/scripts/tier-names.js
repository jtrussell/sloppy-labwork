(function () {
  const INDEX_PLACEHOLDER = /__prefix__/g
  const editor = document.querySelector('[data-tier-names]')
  if (!editor) return

  const table = editor.querySelector('[data-tier-table]')
  const rows = editor.querySelector('[data-tier-rows]')
  const rowTemplate = editor.querySelector('[data-tier-row-template]')
  const totalForms = editor.querySelector('input[name$="-TOTAL_FORMS"]')

  function removalCheckboxOf(row) {
    return row.querySelector('input[type="checkbox"][name$="-DELETE"]')
  }

  function keptRows() {
    return Array.from(rows.querySelectorAll('[data-tier-row]')).filter(function (row) {
      return !row.hidden
    })
  }

  function renumberTiers() {
    const kept = keptRows()
    kept.forEach(function (row, position) {
      row.querySelectorAll('[data-tier-number]').forEach(function (number) {
        number.textContent = position + 1
      })
    })
    table.hidden = kept.length === 0
  }

  function addTier() {
    const nextIndex = Number(totalForms.value)
    const holder = document.createElement('tbody')
    holder.innerHTML = rowTemplate.innerHTML.replace(INDEX_PLACEHOLDER, nextIndex)
    const row = holder.querySelector('[data-tier-row]')
    rows.appendChild(row)
    totalForms.value = nextIndex + 1
    renumberTiers()
    row.querySelector('input[type="text"]').focus()
  }

  function removeTier(row) {
    removalCheckboxOf(row).checked = true
    row.hidden = true
    renumberTiers()
    editor.querySelector('[data-tier-add]').focus()
  }

  function hideTiersMarkedForRemoval() {
    rows.querySelectorAll('[data-tier-row]').forEach(function (row) {
      row.hidden = removalCheckboxOf(row).checked
    })
  }

  editor.addEventListener('click', function (event) {
    if (event.target.closest('[data-tier-add]')) {
      addTier()
      return
    }
    const removeButton = event.target.closest('[data-tier-remove]')
    if (removeButton) removeTier(removeButton.closest('[data-tier-row]'))
  })

  hideTiersMarkedForRemoval()
  renumberTiers()
})()
