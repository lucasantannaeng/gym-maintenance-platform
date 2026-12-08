const fs = require('fs');
const buf = fs.readFileSync('package.json', 'utf8');
const lines = buf.split('\n');
for (let i = 20; i < 35; i++) {
  console.log(`${i+1}: ${JSON.stringify(lines[i])} (len=${lines[i].length})`);
  if (lines[i]) {
    const codes = [...lines[i]].map(c => c.charCodeAt(0));
    console.log(`   codes: ${codes}`);
  }
}