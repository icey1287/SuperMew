<template>
  <section class="upload-section">
    <div class="upload-section-head">
      <span class="upload-title-icon"><i class="fa-solid fa-cloud-arrow-up"></i></span>
      <div>
        <h2>快速入库</h2>
        <p>解析结构、三级分块并写入混合索引。</p>
      </div>
    </div>

    <input
      ref="fileInputRef"
      type="file"
      accept=".pdf,.doc,.docx,.xls,.xlsx,.html,.htm"
      hidden
      @change="onFileSelect"
    />

    <button
      type="button"
      class="upload-dropzone"
      :disabled="documentStore.isUploading"
      @click="triggerFileSelect"
      @dragover.prevent
      @drop.prevent="onFileDrop"
    >
      <span class="dropzone-icon"><i class="fa-solid fa-arrow-up-from-bracket"></i></span>
      <strong>{{ uploadName || '拖放文件到这里' }}</strong>
      <span v-if="documentStore.selectedFile">{{
        formatFileSize(documentStore.selectedFile.size)
      }}</span>
      <span v-else-if="documentStore.isUploading">正在处理此文件</span>
      <span v-else>或点击选择 PDF、Word、Excel、HTML 文件</span>
    </button>

    <div v-if="documentStore.selectedFile" class="selected-file">
      <span class="selected-file-icon"><i class="fa-regular fa-file-lines"></i></span>
      <span class="selected-file-copy">
        <strong>{{ documentStore.selectedFile.name }}</strong>
        <small
          >{{ formatFileSize(documentStore.selectedFile.size)
          }}{{ waiting ? ' · 等待上传' : '' }}</small
        >
      </span>
      <button
        type="button"
        class="btn-primary"
        :disabled="documentStore.isUploading"
        @click="onUpload"
      >
        <i
          :class="
            documentStore.isUploading ? 'fa-solid fa-spinner fa-spin' : 'fa-solid fa-arrow-up'
          "
        ></i>
        {{ documentStore.isUploading ? '处理中' : '开始上传' }}
      </button>
    </div>

    <div
      v-if="documentStore.uploadSteps.length"
      :class="['upload-progress', { collapsed: documentStore.uploadProgressCollapsed }]"
    >
      <button type="button" class="upload-progress-header" @click="onToggleCollapse">
        <span>
          <strong v-if="!uploadName && documentStore.uploadFilename">{{
            documentStore.uploadFilename
          }}</strong>
          <strong :class="{ 'upload-error': hasFailed }">{{
            documentStore.uploadProgress || '上传进度'
          }}</strong>
          <template v-if="vectors">
            <small
              >已计算 {{ vectors.encoded }} / {{ vectors.total }} · 已写入 {{ vectors.written }} /
              {{ vectors.total }}</small
            >
            <small v-if="vectors.measuring">{{ estimate }}</small>
          </template>
          <small v-else
            >{{ completedSteps }} / {{ documentStore.uploadSteps.length }} 个阶段完成</small
          >
        </span>
        <span class="upload-toggle">
          {{ documentStore.uploadProgressCollapsed ? '展开' : '收起' }}
          <i
            :class="
              documentStore.uploadProgressCollapsed
                ? 'fa-solid fa-chevron-down'
                : 'fa-solid fa-chevron-up'
            "
          ></i>
        </span>
      </button>

      <div v-show="!documentStore.uploadProgressCollapsed" class="upload-step-list">
        <div
          v-for="step in documentStore.uploadSteps"
          :key="step.key"
          :class="['upload-step', 'upload-step-' + step.status]"
        >
          <div class="upload-step-header">
            <span class="upload-step-label">
              <i :class="stepIcon(step.status)"></i>
              {{ step.label }}
            </span>
            <span class="upload-step-percent">{{ step.percent }}%</span>
          </div>
          <div class="upload-step-bar">
            <div class="upload-step-fill" :style="{ width: step.percent + '%' }"></div>
          </div>
          <div
            v-if="step.message && !documentStore.uploadProgress.startsWith(step.message)"
            class="upload-step-message"
          >
            {{ step.message }}
          </div>
        </div>
      </div>
    </div>

    <div class="upload-pipeline-note">
      <div>
        <span>01</span>
        <p><strong>结构解析</strong><small>识别章节、表格与页面</small></p>
      </div>
      <div>
        <span>02</span>
        <p><strong>三级分块</strong><small>保留父子上下文关系</small></p>
      </div>
      <div>
        <span>03</span>
        <p><strong>混合索引</strong><small>Dense + BM25 同步写入</small></p>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue';
import { storeToRefs } from 'pinia';
import { useDocumentStore } from '@/stores/documents';
import type { UploadStep } from '@/types/document';

const documentStore = useDocumentStore();
const fileInputRef = ref<HTMLInputElement | null>(null);
const { vectorProgress: vectors } = storeToRefs(documentStore);
const uploadName = computed(
  () =>
    documentStore.selectedFile?.name || (documentStore.isUploading && documentStore.uploadFilename)
);
const waiting = computed(() => !documentStore.isUploading && !documentStore.activeUploadJobId);

function formatRemaining(seconds: number) {
  if (seconds < 60) return `${seconds} 秒`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} 分 ${seconds % 60} 秒`;
  return `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分`;
}

const estimate = computed(() => {
  const { speed, eta } = vectors.value ?? {};
  if (!speed || eta == null) return '速度和剩余时间估算中';
  const rate = speed < 0.01 ? '< 0.01' : speed.toFixed(2);
  return `${rate} 片段/秒 · 预计剩余 ${formatRemaining(eta)}`;
});

const hasFailed = computed(() =>
  documentStore.uploadSteps.some((step) => step.status === 'failed')
);
const completedSteps = computed(
  () => documentStore.uploadSteps.filter((step) => step.status === 'completed').length
);

const triggerFileSelect = () => {
  fileInputRef.value?.click();
};

const setSelectedFile = (file: File) => {
  if (documentStore.isUploading) return;
  documentStore.selectedFile = file;
  documentStore.uploadFilename = '';
  documentStore.vectorProgress = null;
  documentStore.uploadProgress = '';
  documentStore.uploadSteps = documentStore.createUploadSteps();
  documentStore.uploadProgressCollapsed = false;
  documentStore.activeUploadJobId = '';
};

const onFileSelect = (event: Event) => {
  const input = event.target as HTMLInputElement;
  if (input.files?.length) setSelectedFile(input.files[0]);
  input.value = '';
};

const onFileDrop = (event: DragEvent) => {
  const file = event.dataTransfer?.files?.[0];
  if (file) setSelectedFile(file);
};

const onUpload = async () => {
  try {
    await documentStore.uploadDocument();
  } catch (error: any) {
    alert('上传文档失败：' + error.message);
  }
};

const onToggleCollapse = () => {
  documentStore.uploadProgressCollapsed = !documentStore.uploadProgressCollapsed;
};

const formatFileSize = (bytes: number) => {
  if (bytes < 1024 * 1024) return Math.max(1, Math.round(bytes / 1024)) + ' KB';
  return (bytes / 1024 / 1024).toFixed(1) + ' MB';
};

const stepIcon = (status: UploadStep['status']) => {
  if (status === 'completed') return 'fa-solid fa-check';
  if (status === 'running') return 'fa-solid fa-spinner fa-spin';
  if (status === 'failed') return 'fa-solid fa-xmark';
  return 'fa-solid fa-circle';
};
</script>
