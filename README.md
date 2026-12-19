# Multiview 3D Studio — add-on para Blender

Add-on para o Blender que faz o ciclo entre imagens 2D e modelos 3D:

1. **Imagens → 3D**: envia de 1 a 4 vistas (Frente, Costas, Esquerda, Direita) para um Space gratuito do Hugging Face (`tencent/Hunyuan3D-2mv`) e importa o modelo `.glb` gerado.
2. **3D → 2D**: renderiza vistas ortográficas do modelo selecionado para edição em qualquer editor de imagem (Imagine, Krita, GIMP...).
3. **2D → 3D**: projeta as vistas editadas de volta na textura UV do modelo.

Os passos 2 e 3, incluindo o **alinhamento automático**, são **100% locais** e funcionam sem conta, token ou internet do Hugging Face. O Hugging Face só é usado no passo 1, para criar um modelo 3D a partir de imagens.

Versão do add-on: 0.4.0. Testado no Blender 5.3.1 (Linux x64). Licença: GPL-3.0-or-later (veja `LICENSE`).

---

## 1. Arquitetura dos arquivos

| Arquivo | Função |
|---|---|
| `__init__.py` | Registro do add-on, preferências, propriedades da cena, operadores (`mv3d.*`) e painéis da aba **Multiview 3D**. Faz as chamadas ao Hugging Face em uma thread separada para não travar a interface. Desde a 0.4.0, também coordena as operações locais em segundo plano (alinhamento e projeção) ou em passos (exportação), com progresso e cancelamento. |
| `hf_backend.py` | Cliente do Hugging Face, sem depender do `bpy`. Procura o token, conecta ao Space via `gradio_client`, confere a API (`inspect_space`, sem gastar cota), envia as vistas para `/shape_generation` e salva o `.glb`. Traduz erros em mensagens compreensíveis (`friendly_error`). |
| `local_views.py` | Núcleo 100% local. `export_views()` cria as câmeras ortográficas, renderiza os PNGs, os mapas de profundidade e o `multiview_cameras.json`. `project_views()` rasteriza a UV com numpy, projeta cada vista com peso pela normal, usa a profundidade para oclusão e liga a textura ao material. Na 0.4.0 a projeção foi dividida em `project_prepare()` (thread principal, lê dados do Blender), `project_compute()` (só numpy, pode rodar em thread, aceita progresso e cancelamento) e `project_apply()` (thread principal, grava a textura). A exportação em passos usa a classe `ExportJob` (`prepare`, `step`, `finish`, `cleanup`). A rasterização UV antiga, em laço Python, ficou guardada como `_raster_uv_reference()` só para testes de equivalência. |
| `auto_align.py` | Alinhamento automático pela silhueta (versão 0.3.0). Separa o sujeito do fundo da imagem original, procura escala e deslocamento que maximizam o IoU com a silhueta da vista exportada e salva as prévias em `aligned/`. Na 0.4.0 foi dividido em `align_prepare()` (carrega imagens), `align_compute_all()` (só numpy, em thread, cancelável) e `align_save_all()` (salva as prévias). |
| `logger.py` | Log em arquivo com rotação (`RotatingFileHandler`) e sanitização de tokens (`hf_` seguido de 20 ou mais letras/números vira `hf_[REDACTED]`; nomes curtos como `hf_check` continuam legíveis). |
| `libs/` | `gradio_client` 2.7.2 e dependências, instalados só para este add-on (não mexe no Python do sistema). É adicionado ao `sys.path` pelo `hf_backend.py`. Não faz parte do repositório Git; instale com `requirements.txt` (veja a seção 2). |
| `requirements.txt` | Lista de dependências Python do módulo Hugging Face (`gradio_client>=2.0.0`). |
| `LICENSE` | Texto da GNU General Public License v3.0. |
| `README.md` | Este documento. |

### Convenção das vistas

O Blender considera a frente do objeto como **-Y**:

| Vista | Posição da câmera | Direção do olhar |
|---|---|---|
| `front` (Frente) | -Y | +Y |
| `back` (Costas) | +Y | -Y |
| `left` (Esquerda) | -X | +X |
| `right` (Direita) | +X | -X |
| `top` (Topo, opcional) | +Z | -Z |
| `bottom` (Base, opcional) | -Z | +Z |

As câmeras exportadas também ficam na cena, na coleção `MV3D_Views`, para conferência.

---

## 2. Instalação e atualização (Blender 5.3+)

No notebook (`keep-os`):

- Código-fonte: `~/projetos/multiview_3d_studio`
- Instalação: link simbólico `~/.config/blender/5.3/scripts/addons/multiview_3d_studio` → `~/projetos/multiview_3d_studio`
- O add-on já está habilitado nas preferências do Blender.

Para reinstalar o link, se necessário:

```bash
mkdir -p ~/.config/blender/5.3/scripts/addons
ln -sfn ~/projetos/multiview_3d_studio ~/.config/blender/5.3/scripts/addons/multiview_3d_studio
```

Depois, no Blender: **Edit > Preferences > Add-ons**, procurar "Multiview 3D Studio" e marcar a caixa. Também dá para habilitar pelo terminal:

```bash
blender -b --python-expr "import bpy; bpy.ops.preferences.addon_enable(module='multiview_3d_studio'); bpy.ops.wm.save_userpref()"
```

**Atualização:** como a instalação é um link para a pasta do projeto, basta substituir os arquivos em `~/projetos/multiview_3d_studio` e reiniciar o Blender (ou usar **Reload Scripts**). Antes de alterar um arquivo, guarde uma cópia com `cp -n arquivo arquivo.bak-AAAAMMDD`.

**Instalar a partir do GitHub:** baixe ou clone `https://github.com/ZeroGhayan/multiview-3d-studio`, copie a pasta `multiview_3d_studio/` para a pasta de add-ons do Blender (ou crie um link para ela) e habilite o add-on. Os fluxos locais (exportar, alinhar, projetar) funcionam só com o numpy que já vem com o Blender. Para o módulo do Hugging Face, instale o `gradio_client` na pasta `libs/` do add-on, como abaixo.

**Instalar/reinstalar o `gradio_client`** (só é necessário para o módulo Hugging Face; os fluxos locais não precisam dele):

```bash
cd ~/projetos/multiview_3d_studio
~/blender-5.3.1-linux-x64/5.3/python/bin/python3.13 -m pip install --target libs -r ../requirements.txt
# ou, sem o requirements.txt:
~/blender-5.3.1-linux-x64/5.3/python/bin/python3.13 -m pip install --target libs "gradio_client>=2.0.0"
```

O comando acima é executado dentro da pasta `multiview_3d_studio/`; o `requirements.txt` fica na raiz do repositório. Ajuste o caminho do Python para o da sua instalação do Blender (use sempre o Python que vem com o Blender, não o do sistema). Como alternativa, o `gradio_client` pode ser instalado direto no Python do Blender (sem `--target libs`), mas a pasta `libs/` evita mexer nele.

---

## 3. Token do Hugging Face

O token é opcional, mas recomendado: sem login a cota diária do ZeroGPU é menor.

**Ordem de busca** (`resolve_token` em `hf_backend.py`):

1. Campo **Token Hugging Face** nas preferências do add-on (Edit > Preferences > Add-ons > Multiview 3D Studio). O campo é oculto como senha.
2. Variável de ambiente `HF_TOKEN`.
3. Arquivo `~/.config/blender-multiview/hf_token`.
4. Arquivo `~/hf_token_Blender.txt`.

Para criar um token: https://huggingface.co/settings/tokens, tipo **Read**.

**Permissão recomendada** para os arquivos de token (só o dono lê e escreve):

```bash
chmod 600 ~/hf_token_Blender.txt
chmod 600 ~/.config/blender-multiview/hf_token
```

Se o arquivo puder ser lido por outros usuários, o painel e o log mostram um aviso pedindo `chmod 600`.

O valor do token **nunca** é gravado no log. O log registra apenas se um token foi encontrado e de qual origem ele veio.

### Cota do ZeroGPU

| Quem usa | Cota diária de GPU |
|---|---|
| Sem login | 2 minutos |
| Conta gratuita (com token) | 5 minutos |
| PRO | 40 minutos |

A cota volta 24 horas depois do primeiro uso. Pode haver fila. O botão **Verificar conexão com o Space** só lê a API e não gasta cota.

O Space `tencent/Hunyuan3D-2mv` devolve o modelo **sem textura** (a geração de textura está desativada nele). A textura pode ser feita depois com o fluxo local 3D → 2D → edição → 2D → 3D. A licença do Hunyuan3D é a Tencent Hunyuan, que não permite uso comercial.

---

## 4. Fluxo de uso

Abra a 3D Viewport, aperte **N** e escolha a aba **Multiview 3D**.

### 4.1 Imagens → 3D (Hugging Face)

1. Na seção **Reconstrução 3D (Hugging Face)**, confira a linha do token.
2. Opcional: nas preferências do add-on, use **Verificar conexão com o Space**.
3. Escolha as imagens em **Frente**, **Costas**, **Esquerda** e **Direita** (pelo menos uma).
4. Ajuste **Pasta de saída** (padrão `//multiview_3d/hf/`, ao lado do arquivo .blend; se o arquivo ainda não foi salvo, usa `~/multiview_3d/hf`).
5. Clique em **Gerar 3D a partir das imagens**. O status aparece no painel (fila, geração). **ESC** ou **Cancelar geração** interrompe.
6. Ao terminar, o `.glb` é salvo e importado na cena.

### 4.2 3D → 2D (exportar vistas)

1. Selecione a malha.
2. Na seção **1. Exportar vistas (3D → 2D) — local**, escolha a pasta, a resolução (padrão 1024), a margem, e se quer Topo/Base e profundidade.
3. Clique em **Exportar vistas ortográficas**.
4. Saída: `front.png`, `back.png`, `left.png`, `right.png` (e `top.png`/`bottom.png`), `depth/<vista>_Depth.exr` e `multiview_cameras.json`.

Edite os PNGs mantendo o **mesmo tamanho** e o **mesmo enquadramento**. Se salvar com outro nome, use o sufixo (por exemplo `front_edit.png`) e informe `_edit` no campo **Sufixo das editadas**.

### 4.3 2D → 3D (projetar de volta)

1. Selecione a malha que recebeu as vistas. Ela precisa estar na mesma posição, rotação e escala de quando as vistas foram exportadas.
2. Na seção **2. Alinhar e projetar textura (2D → 3D) — local**, escolha a pasta das vistas, o sufixo, o tamanho da textura, a nitidez da mistura e se usa profundidade.
3. Clique em **Projetar vistas na textura**.
4. Saída: `<objeto>_multiview.png` na pasta das vistas, aplicada ao material do objeto.

Limitação conhecida: em formas curvas ou com partes sobrepostas (orelhas, bordas), pode haver algum vazamento de cor de vistas vizinhas.

### 4.4 Alinhamento automático das imagens originais (0.3.0)

O alinhamento é **100% local**: não usa o Hugging Face, não precisa de token e não gasta cota.

Serve quando as imagens originais (por exemplo, as geradas no Imagine) não têm o mesmo enquadramento, tamanho ou posição das vistas exportadas. O add-on encaixa cada original sobre a silhueta da vista exportada correspondente.

**Como usar**

1. Exporte as vistas (seção 4.2). A pasta das vistas precisa ter `multiview_cameras.json` e os `<vista>.png`.
2. Na seção **2. Alinhar e projetar textura (2D → 3D) — local**, no quadro **Alinhamento automático**, marque **Alinhar imagens originais às vistas exportadas**.
3. Escolha a origem das imagens:
   - **Escolher arquivos/pasta próprios** (padrão): escolha uma pasta com arquivos `front`, `back`, `left`, `right`, `top`, `bottom` (`.png`, `.jpg`, `.jpeg`, `.webp`...) e/ou escolha cada arquivo.
   - **Reaproveitar as 4 imagens da seção Hugging Face** (opcional): usa Frente/Costas/Esquerda/Direita já escolhidas na seção de reconstrução, sem precisar escolhê-las de novo. Isso só lê esses arquivos do disco; não faz nenhuma chamada ao Hugging Face.
4. Opcional: clique em **Só alinhar (gerar prévia)** para gerar as prévias sem projetar.
5. Abra `<pasta das vistas>/aligned/<vista>_aligned.png` e confira se cada imagem encaixou.
6. Clique em **Projetar vistas na textura**. Com o alinhamento ligado, ele alinha e projeta a partir das imagens em `aligned/`. As vistas exportadas originais não são alteradas.
7. O relatório do Blender e o painel mostram o IoU médio e a pasta das prévias.

**Como funciona**

1. **Máscara do sujeito**: se a original tiver canal alpha real (pelo menos 1% dos pixels com alpha < 0,95), usa `alpha > 0,5`. Senão, estima a cor do fundo pela mediana das bordas e faz um flood-fill a partir das 4 bordas, removendo só o fundo ligado às bordas. Partes internas com cor parecida com o fundo não viram buracos.
2. **Tolerância de fundo** (padrão 0,10; faixa 0,01 a 0,40): quanto um pixel pode diferir da cor do fundo e ainda ser considerado fundo. Aumente se sobrar fundo em volta do personagem; diminua se o flood-fill comer partes do personagem.
3. **Alinhamento**: calcula o bounding box das duas silhuetas, começa com escala uniforme e centros coincidentes e refina em três etapas (grosseira → fina), em resolução reduzida (~128 px), testando deslocamentos em X/Y e escala uniforme de até ±15% por etapa, maximizando o IoU. Assim rabos, cabelos ou fragmentos soltos pesam pouco no encaixe do corpo.
4. **Espelhamento**: também calcula o IoU com a imagem espelhada horizontalmente. Se o espelho melhorar o IoU em mais de 0,08:
   - com **Permitir espelhamento automático** ligado, a imagem é espelhada;
   - desligado (padrão), a imagem não é espelhada e o log registra um aviso, útil para descobrir quando esquerda/direita ou a orientação vieram invertidas.
5. **Prévia**: a original transformada é salva no tamanho da vista exportada. O alpha é a silhueta do modelo dilatada em 3 px, e essa borda é preenchida com a cor mais próxima do sujeito, para evitar bordas escuras na projeção.

**IoU (Intersection over Union)**: área em que as duas silhuetas coincidem dividida pela área ocupada pelas duas juntas. Vai de 0 (nenhuma sobreposição) a 1 (silhuetas idênticas). Acima de ~0,85 o encaixe costuma ser bom. Se a pose ou as proporções do desenho forem diferentes das do modelo, o IoU fica menor mesmo com o melhor alinhamento possível; confira a prévia.

**Limitações**: o alinhamento só usa escala uniforme e deslocamento (não gira, não deforma e não corrige perspectiva). A imagem original deve estar em vista ortográfica aproximada e na mesma pose do modelo.

**Log**: cada vista registra modo de fundo, IoU inicial, IoU final, IoU espelhado, escala, dx, dy e caminho salvo.

### 4.5 Operações locais responsivas (0.4.0)

Nas versões até 0.3.1, exportar, alinhar e projetar rodavam inteiros na thread principal do Blender. Em malhas densas (as geradas pelo Hunyuan3D têm de ~170 mil a ~340 mil triângulos) a projeção levava dezenas de segundos, e o sistema podia marcar o Blender como "não está respondendo".

Na 0.4.0:

- **Exportar vistas (3D → 2D):** na interface, o operador é modal e renderiza **uma vista por passo**, devolvendo o controle ao Blender entre as vistas. O painel mostra `Renderizando vista 2/4 (back)...`. **Esc** ou **Cancelar** interrompe e restaura a cena (câmera, resolução, mundo, compositor, objetos escondidos) e remove as câmeras e luzes temporárias.
- **Alinhar e projetar (2D → 3D):** a thread principal só faz o que precisa do Blender (ler a malha e as UVs, carregar os pixels das imagens, criar UV com Smart UV Project se faltar e, no fim, gravar a textura e ligar ao material). Todo o cálculo pesado em numpy roda em uma **thread em segundo plano**, acompanhada por um operador modal com timer de 0,15 s. O painel mostra o andamento (`Alinhando vista 2/4...`, `Rasterizando triângulos 45%...`, `Projetando vista 3/4...`, `Preenchendo bordas e sangria da textura...`). **Esc** ou **Cancelar** interrompe em pouco tempo; nesse caso nada é gravado na fase cancelada.
- Enquanto uma operação local está em andamento, os botões das outras operações locais ficam desativados.
- **Modo headless** (`blender -b`, scripts): tudo roda de forma síncrona, como antes, então scripts que chamam `bpy.ops.mv3d.export_views()`, `mv3d.align_preview()` e `mv3d.project_views()` continuam funcionando.
- **Otimização para malhas densas:** a rasterização UV, que antes fazia um laço Python por triângulo, passou a ser feita em lotes vetorizados em numpy (agrupando triângulos por tamanho de caixa), incluindo os triângulos menores que um texel. O preenchimento de bordas/sangria também foi acelerado. O resultado é idêntico ao da 0.3.1 (diferença máxima de 0 nos pixels da textura nos testes).
- Limitação: cada render de vista ainda bloqueia a interface durante aquele render (alguns segundos por vista); a interface volta a responder entre uma vista e outra.
- Observação de teste: o modo em segundo plano e o cancelamento foram verificados em `blender -b` (caminho síncrono e cancelamento das threads/laços). O comportamento modal na interface gráfica segue o mesmo padrão já usado na geração do Hugging Face.

**Tempos medidos** (Blender 5.3.1, notebook, projeção com textura 1024 e 4 vistas, modo headless):

| Modelo | Triângulos | 0.3.1 | 0.4.0 |
|---|---|---|---|
| Thunderwolf (`geometry_0`) | 342.658 | ~40 s | ~10 s |
| Nyra (`geometry_0`) | 249.070 | ~36 s | ~13 s |

Os tempos variam com a carga da máquina.

---

## 5. Logs e diagnóstico

- Pasta: `~/.config/blender-multiview/`
- Arquivo: `~/.config/blender-multiview/multiview.log`
- Rotação: 2 MB por arquivo, até 3 backups (`multiview.log.1`, `.2`, `.3`).
- Formato: `data hora fuso [NÍVEL] [thread] mensagem`. O horário é o local da máquina.
- No painel, a seção **Logs** (recolhida) tem o botão **Abrir pasta de logs** e mostra o caminho do arquivo.

Para acompanhar ao vivo no terminal:

```bash
tail -f ~/.config/blender-multiview/multiview.log
```

Para ver só erros e avisos:

```bash
grep -E "\[(ERROR|WARNING)\]" ~/.config/blender-multiview/multiview.log*
```

### O que é registrado

| Evento | Informações |
|---|---|
| Carregamento do add-on | Versão do add-on, do Blender, do Python, sistema, versão do `gradio_client`, pasta do add-on |
| Verificar conexão | Space, se há token e a origem, endpoints encontrados, parâmetros de `/shape_generation`, tempo, falhas com traceback |
| Geração 3D no HF | Space, vistas enviadas (caminho, resolução, tamanho), parâmetros pedidos e enviados, tempo total, `.glb` salvo, objetos importados, cancelamento, timeout, erro com traceback |
| Exportar vistas | Objetos, resolução, margem, vistas e arquivos gerados, metadados, tempo, pasta, erro com traceback |
| Projetar vistas | Objeto, pasta, sufixo, vistas usadas e puladas, criação de UV, textura salva, material, texels da malha e pintados, tempo total e por etapa (rasterização, projeção), número de triângulos, erro com traceback |
| Operações em segundo plano (0.4.0) | Início do trabalho local, thread que fez o cálculo (ex.: `MV3D-project`), andamento por vista da exportação, cancelamento pedido/concluído, restauração da cena após cancelar a exportação |

### Como diagnosticar

1. Repita a ação que deu erro.
2. Abra o log e procure a última linha `[ERROR]`. O traceback logo abaixo mostra o arquivo e a linha.
3. Para problemas com o Hugging Face, veja se o token foi encontrado e de qual origem, qual Space foi usado e a mensagem (cota esgotada, token inválido, fila, tempo esgotado, rede).
4. Ao pedir ajuda, envie o trecho do log. Mesmo assim, confira que não há dados pessoais nos caminhos.

Se o log não for criado, confira se `~/.config/blender-multiview/` existe e se o usuário tem permissão de escrita nela.

---

## 6. Roadmap

Próximas melhorias planejadas:

- **GPU NVIDIA/CUDA:** usar a GPU quando disponível, tanto para reconstrução 3D local (alternativa ao Space do Hugging Face) quanto para acelerar o render das vistas, com volta segura para CPU.
- **Vistas auxiliares 3/4 e câmeras livres:** exportar e projetar vistas em ângulos intermediários (3/4) ou a partir de câmeras escolhidas na cena, usando as matrizes já salvas em `multiview_cameras.json`.
- **Cortes e seções:** plano de corte configurável (eixo X/Y/Z ou um objeto/plano da cena) para exportar seções do modelo.
- **6 vistas em backends compatíveis:** os Spaces atuais do Hunyuan3D aceitam só Frente, Costas, Esquerda e Direita; Topo e Base serão habilitados na reconstrução se um backend futuro aceitar 6 vistas.

## 7. Licença e colaboração

GPL-3.0-or-later. Veja o arquivo `LICENSE`. Contribuições são bem-vindas: forks, pull requests e revisões completas. Ao relatar um problema, inclua o trecho do log (sem dados pessoais) e a versão do Blender.
