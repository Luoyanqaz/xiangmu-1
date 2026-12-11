<template>
  <el-button @click="visible = true">账号邮件记录</el-button>
  <el-dialog v-model="visible" title="账号邮件记录" width="90%" @open="search">
    <el-form inline @submit.prevent="search">
      <el-form-item label="学校"><el-input v-model="term" placeholder="学校名称" clearable /></el-form-item>
      <el-form-item label="最近发送状态">
        <el-select v-model="filter" clearable style="width: 185px" @change="search">
          <el-option v-for="(name, key) in labels" :key="key" :label="name" :value="key" />
        </el-select>
      </el-form-item>
      <el-button native-type="submit">查询</el-button>
    </el-form>
    <el-table :data="rows" v-loading="loading">
      <el-table-column prop="name" label="学校" min-width="140" />
      <el-table-column prop="recipient" label="登记邮箱" min-width="160" />
      <el-table-column label="最近发送时间" min-width="160"><template #default="{ row }">{{ time(row.last) }}</template></el-table-column>
      <el-table-column label="触发操作"><template #default="{ row }">{{ row.last?.operation || '—' }}</template></el-table-column>
      <el-table-column label="状态 / 原因" min-width="175"><template #default="{ row }">{{ labels[row.last?.status || 'untracked'] }} {{ row.last?.reason }}</template></el-table-column>
      <el-table-column label="操作" width="130"><template #default="{ row }">
        <el-button link @click="history(row)">明细</el-button>
        <el-button link type="primary" :disabled="sending" @click="resend(row)">补发</el-button>
      </template></el-table-column>
    </el-table>
    <el-pagination layout="total, prev, pager, next" :page-size="20" :total="total" :current-page="page" @current-change="load" />
    <el-dialog v-model="showHistory" append-to-body :title="historyTitle" width="78%">
      <el-table :data="entries" empty-text="尚无发送记录">
        <el-table-column label="时间"><template #default="{ row }">{{ time(row) }}</template></el-table-column>
        <el-table-column prop="operation" label="触发操作" />
        <el-table-column prop="recipient" label="当时收件邮箱" />
        <el-table-column label="状态"><template #default="{ row }">{{ labels[row.status] }}</template></el-table-column>
        <el-table-column prop="reason" label="原因" />
      </el-table>
    </el-dialog>
  </el-dialog>
</template>

<script setup>
import { ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { apiGet, apiPost } from '@/utils/api'

const labels = { accepted: '已提交邮件服务', failed: '发送失败', unknown: '投递结果待核实', pending: '等待发送结果', untracked: '无发送记录' }
const visible = ref(false), showHistory = ref(false), loading = ref(false), sending = ref(false)
const term = ref(''), filter = ref(''), historyTitle = ref('')
const rows = ref([]), entries = ref([]), total = ref(0), page = ref(1)
const time = row => row ? new Date(row.created_at).toLocaleString() : '—'
const search = () => load(1)
let revision = 0
async function load(number) {
  const current = ++revision
  loading.value = true
  try {
    const params = new URLSearchParams({ page: number, search: term.value, status: filter.value || '' })
    const { res, data } = await apiGet('/api/account-mail/?' + params)
    if (!res.ok) throw new Error('读取发送记录失败')
    if (revision === current) {
      rows.value = data.rows
      page.value = data.page
      total.value = data.total
    }
  } catch (e) { ElMessage.error(e.message) }
  finally { if (revision === current) loading.value = false }
}
async function history(row) {
  try {
    const { res, data } = await apiGet('/api/account-mail/' + row.id + '/')
    if (!res.ok) throw new Error('读取发送明细失败')
    entries.value = data
    historyTitle.value = row.name + ' · 发送明细'
    showHistory.value = true
  } catch (e) { ElMessage.error(e.message) }
}
async function resend(row) {
  if (sending.value) return
  sending.value = true
  try {
    await ElMessageBox.confirm(`请先核实学校未收到通知及邮箱归属。确认向 ${row.name} 的登记邮箱 ${row.recipient} 发送账号信息？`,
      '确认单校补发', { confirmButtonText: '确认发送', cancelButtonText: '取消' })
    const { res, data } = await apiPost('/api/account-mail/' + row.id + '/',
      { last_id: row.last?.id ?? null, recipient: row.recipient, confirmed: true })
    if (!res.ok) throw new Error(data.error || '补发失败')
    ElMessage[data.status === 'accepted' ? 'success' : 'warning'](data.reason || labels[data.status])
  } catch (e) { if (e !== 'cancel' && e !== 'close') ElMessage.error(e.message) }
  finally { sending.value = false; await load(page.value) }
}
</script>
