document.addEventListener('alpine:init', () => {
  const UNSORTED_GROUP = ''

  Alpine.data('groupingField', () => ({
    init() {
      this.refreshCounts()
    },

    placeItemInChosenGroup(groupSelect) {
      const item = groupSelect.closest('[data-grouping-item]')
      const chosenList = this.findList(groupSelect.value)
      if (!item || !chosenList || chosenList.contains(item)) return
      chosenList.append(item)
      groupSelect.focus()
      this.refreshCounts()
    },

    matchSelectsToLists() {
      this.lists().forEach((list) => {
        list
          .querySelectorAll('[data-grouping-item] select')
          .forEach((groupSelect) => {
            groupSelect.value = list.dataset.group
          })
      })
      this.refreshCounts()
    },

    lists() {
      return [...this.$root.querySelectorAll('[data-grouping-list]')]
    },

    findList(group) {
      return this.lists().find((list) => list.dataset.group === group)
    },

    countItemsIn(container) {
      return container.querySelectorAll('[data-grouping-item]').length
    },

    refreshCounts() {
      this.lists().forEach((list) => {
        list
          .closest('[data-grouping-zone]')
          .querySelector('[data-grouping-count]').textContent =
          this.countItemsIn(list)
      })
      const itemCount = this.countItemsIn(this.$root)
      const sortedCount =
        itemCount - this.countItemsIn(this.findList(UNSORTED_GROUP))
      this.$root.querySelector('[data-grouping-progress]').textContent =
        `${sortedCount} of ${itemCount} sorted`
    },
  }))
})
