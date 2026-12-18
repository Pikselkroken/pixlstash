<!--
  The red block at the top of a dialog that asks before something is gone for
  good (#3858): how many, of what, and that there is no undo. Red at any number:
  the undo notice's colours grade a change you can take back, and this is not
  one. Any count the dialog's own sentence repeated belongs here instead.
-->
<template>
  <div class="loss-block">
    <b>{{ count.toLocaleString() }}</b>
    <span>{{ label }}<br />{{ note }}</span>
  </div>
</template>

<script setup>
defineProps({
  count: { type: Number, required: true },
  /** What is lost, in the number the count asks for: "pictures and their files". */
  label: { type: String, required: true },
  note: { type: String, default: "There is no undo." },
});
</script>

<style scoped>
.loss-block {
  display: flex;
  align-items: center;
  gap: var(--space-4);
  padding: var(--space-4) var(--space-5);
  font-size: var(--text-sm);
  line-height: var(--leading-snug);
  color: rgb(var(--v-theme-on-error));
  background: rgb(var(--v-theme-error));
  border-radius: var(--radius-md);
}
.loss-block b {
  font-size: var(--text-xl);
  font-weight: var(--weight-semibold);
  line-height: 1.2;
  font-variant-numeric: tabular-nums;
}
</style>
