(function () {
  const board = document.querySelector('[data-box-board]')
  const placementForm = document.querySelector('[data-box-board-form]')
  if (!board || !placementForm) return

  const DRAGGING_CLASS = 'dragging'
  const DROP_TARGET_CLASS = 'box-board__box--drop-target'
  const MEMBER_ID_TYPE = 'text/plain'
  let draggedPlayer = null

  function boxUnder(event) {
    return event.target.closest('[data-box-id]')
  }

  function acceptsDraggedPlayer(box) {
    return !!draggedPlayer && !!box && box.dataset.boxId !== draggedPlayer.dataset.currentBoxId
  }

  function clearDropTargets() {
    board.querySelectorAll('.' + DROP_TARGET_CLASS).forEach(function (box) {
      box.classList.remove(DROP_TARGET_CLASS)
    })
  }

  function choosePlacement(memberId, boxId) {
    placementForm.elements.member.value = memberId
    if (boxId) placementForm.elements.box.value = boxId
  }

  board.addEventListener('click', function (event) {
    const moveButton = event.target.closest('[data-board-player] [data-dialog-open]')
    if (!moveButton) return
    const player = moveButton.closest('[data-board-player]')
    choosePlacement(player.dataset.memberId, player.dataset.currentBoxId)
  })

  board.addEventListener('dragstart', function (event) {
    draggedPlayer = event.target.closest('[data-board-player]')
    if (!draggedPlayer) return
    draggedPlayer.classList.add(DRAGGING_CLASS)
    event.dataTransfer.effectAllowed = 'move'
    event.dataTransfer.setData(MEMBER_ID_TYPE, draggedPlayer.dataset.memberId)
  })

  board.addEventListener('dragover', function (event) {
    const box = boxUnder(event)
    if (!acceptsDraggedPlayer(box)) return
    event.preventDefault()
    event.dataTransfer.dropEffect = 'move'
    if (!box.classList.contains(DROP_TARGET_CLASS)) {
      clearDropTargets()
      box.classList.add(DROP_TARGET_CLASS)
    }
  })

  board.addEventListener('dragleave', function (event) {
    const box = boxUnder(event)
    if (box && !box.contains(event.relatedTarget)) box.classList.remove(DROP_TARGET_CLASS)
  })

  board.addEventListener('dragend', function () {
    if (draggedPlayer) draggedPlayer.classList.remove(DRAGGING_CLASS)
    draggedPlayer = null
    clearDropTargets()
  })

  board.addEventListener('drop', function (event) {
    const box = boxUnder(event)
    if (!acceptsDraggedPlayer(box)) return
    event.preventDefault()
    choosePlacement(draggedPlayer.dataset.memberId, box.dataset.boxId)
    draggedPlayer = null
    board.inert = true
    placementForm.requestSubmit()
  })
})()
