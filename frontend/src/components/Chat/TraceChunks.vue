<template>
  <div v-if="chunks?.length" class="sources">
    <div v-if="title" class="sources-title">{{ title }}</div>
    <ul class="sources-list">
      <li v-for="(chunk, sIndex) in chunks" :key="sIndex" class="source-item">
        <div class="source-title-line">
          <span class="source-file" :title="chunk.filename">{{ chunk.filename }}</span>
          <span v-if="chunkLocation(chunk)" class="source-page"
            >（{{ chunkLocation(chunk) }}）</span
          >
        </div>
        <div class="source-meta-line">
          <span v-if="chunk.rrf_rank" class="source-page">RRF名次：#{{ chunk.rrf_rank }}</span>
          <span
            v-if="chunk.candidate_rank && chunk.candidate_rank !== chunk.rrf_rank"
            class="source-page"
          >
            合并后 #{{ chunk.candidate_rank }}
          </span>
          <span
            v-if="chunk.rerank_score !== null && chunk.rerank_score !== undefined"
            class="source-page"
          >
            Rerank分数：{{ Number(chunk.rerank_score).toFixed(4) }}
          </span>
        </div>
        <div v-if="chunk.text" class="source-excerpt">{{ chunk.text }}</div>
      </li>
    </ul>
  </div>
</template>

<script setup lang="ts">
import type { RetrievedChunk } from '@/types/chat';
import { chunkLocation } from '@/utils/chunkLocation';

defineProps<{
  chunks?: RetrievedChunk[];
  title?: string;
}>();
</script>
