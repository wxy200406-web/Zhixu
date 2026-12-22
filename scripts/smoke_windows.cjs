// Optional Edge verification. Install playwright-core in a temporary NODE_PATH.
const { chromium } = require('playwright-core');

(async () => {
  const browser = await chromium.launch({ channel: 'msedge', headless: true });
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(15000);
    await page.goto(process.argv[2]);
    await page.getByText('其他兼容服务', {exact:true}).click();
    await page.locator('[name=base]').fill('http://127.0.0.1:' + process.argv[3] + '/v1');
    await page.locator('[name=model]').fill('fake');
    const password = page.locator('[name=key]');
    await password.fill('browser-fixture');
    await page.locator('[value=save]').click();
    await page.getByLabel('数学问题').fill('2+2等于几？');
    await page.getByRole('button', { name: '发送', exact: true }).click();
    await page.locator('[data-preview=true]').filter({hasText:'2+2'}).waitFor();
    if ((await page.locator('body').innerText()).includes('PRIVATE')) throw Error('Private stream');
    await page.locator('.reply:not([data-preview])').filter({hasText:'2+2=4'}).waitFor();
    const fixture = await page.getByText('2+2=4', {exact:true}).first().screenshot();
    const picker = page.locator('input[type=file]');
    const file = {name:'exercise.png', mimeType:'image/png', buffer:fixture};
    await picker.setInputFiles(file);
    await page.getByAltText('题目预览').waitFor();
    await page.getByLabel('移除照片').click();
    await picker.setInputFiles(file);
    await page.getByAltText('题目预览').waitFor();
    await page.getByRole('button', { name: '发送', exact: true }).click();
    const answer = page.locator('.reply:not([data-preview]) .answer').last();
    await answer.locator('h2').filter({hasText:'积分方法'}).waitFor();
    await answer.locator('strong').filter({hasText:'幂函数'}).waitFor();
    await answer.locator('li').waitFor();
    await answer.locator('math mfrac').waitFor();
    await page.getByText('模型设置', { exact: true }).click();
    const memory = page.getByRole('switch', {name:'长期记忆'});
    const proactive = page.getByRole('switch', {name:'主动服务'});
    if (await memory.isChecked() || await proactive.isChecked() ||
        await page.locator('[name=max_tokens]').inputValue() !== '24000') throw Error('Defaults');
    await page.locator('[name=max_tokens]').fill('31725');
    await memory.check();
    await proactive.check();
    await page.getByText('保存学习设置').click();
    await page.getByText('学习设置已保存').waitFor();
    if (!await memory.isChecked() || !await proactive.isChecked()) throw Error('Learning settings');
    await page.getByText('编辑配置').click();
    await page.locator('[name=model]').waitFor();
    if (await password.inputValue() || await page.locator('[name=model]').inputValue() !== 'fake')
      throw Error('Settings readback');
    console.log('Edge wizard, save, workspace and settings passed');
  } finally {
    await browser.close();
  }
})();
