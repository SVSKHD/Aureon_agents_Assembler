/**
 * GPU pixel work: layer passes and two-frame transitions. One shared WebGL2 context.
 * Every shader is a pure function of its inputs and seed, so a frame can be drawn in any order.
 */
import type { MaskShape, Pass } from '../fx/registry'
import type { Lut } from '../types'

const VERT = `#version 300 es
in vec2 p; out vec2 v; void main(){ v = p*.5+.5; gl_Position = vec4(p,0.,1.); }`
const HEAD = `#version 300 es
precision highp float; precision highp sampler3D; in vec2 v; out vec4 o;
uniform sampler2D a; uniform sampler2D b; uniform sampler3D lut; uniform vec2 res; uniform vec4 u; uniform float u4; uniform vec4 k0, k1;
float h(vec2 q){ return fract(sin(dot(q, vec2(12.9898,78.233)))*43758.5453); }
float vn(vec2 q){ vec2 i=floor(q), f=fract(q); f=f*f*(3.-2.*f); return mix(mix(h(i),h(i+vec2(1,0)),f.x), mix(h(i+vec2(0,1)),h(i+1.),f.x), f.y); }
float luma(vec3 c){ return dot(c, vec3(.2126,.7152,.0722)); }
`
/** Passes that look at one point only. Those that follow each other are done in one go, for each trip over the picture costs far more than the sums.
 *  They change `c`, the premultiplied colour so far; `head` is what they need before main. */
const POINT: Record<string, { head: string; code: string }> = {
  wheels: { head: 'uniform vec3 wl, wg, wh; uniform vec4 wu;', code: 's=clamp(s*wh+wl*(1.-s),0.,1.); s=pow(s,1./wg); s=clamp(mix(vec3(luma(s)),s,wu.x),0.,1.); c=vec4(s*c.a,c.a);' },
  curves: { head: 'uniform vec4 cu;', code: 'vec3 t=s*(255./256.)+.5/256.; vec3 m=vec3(texture(b,vec2(t.r,.5)).r,texture(b,vec2(t.g,.5)).g,texture(b,vec2(t.b,.5)).b); float y=luma(m); m=clamp(m+texture(b,vec2(y*(255./256.)+.5/256.,.5)).a-y,0.,1.); c=vec4(mix(s,m,cu.x)*c.a,c.a);' },
  // a grey has no hue of its own, so what is nearly grey is left alone; between two colours the change goes over smoothly
  hues: {
    head: 'uniform vec3 hb[8]; const float hc[9]=float[9](0.,30.,60.,120.,180.,225.,270.,315.,360.);',
    code: `float hi=max(s.r,max(s.g,s.b)), lo=min(s.r,min(s.g,s.b)), d=hi-lo; if(d>.004){ float hu=60.*mod(hi==s.r?(s.g-s.b)/d:hi==s.g?2.+(s.b-s.r)/d:4.+(s.r-s.g)/d,6.); vec3 t=vec3(0.);
      for(int i=0;i<8;i++) if(hu>=hc[i]&&hu<hc[i+1]) t=mix(hb[i],hb[i==7?0:i+1],smoothstep(hc[i],hc[i+1],hu));
      t*=smoothstep(.02,.14,d/max(hi,.05)); vec3 n=lo+d*clamp(abs(mod((hu+t.x*30.)/60.+vec3(0.,4.,2.),6.)-3.)-1.,0.,1.); float y=luma(s);
      n=clamp(n+y-luma(n),0.,1.); n=clamp(mix(vec3(y),n,1.+t.y),0.,1.); n=clamp(n*exp2(t.z),0.,1.); c=vec4(n*c.a,c.a); }`,
  },
  chroma: {
    head: `uniform vec3 kc; uniform vec4 ku; vec2 cbcr(vec3 c){ return vec2(dot(c,vec3(-.168736,-.331264,.5)), dot(c,vec3(.5,-.418688,-.081312))); }
float keyed(vec4 c){ return smoothstep(ku.x*.6, ku.x*.6+ku.y*.4+.004, distance(cbcr(c.a>0.?c.rgb/c.a:c.rgb), cbcr(kc))); }`,
    code: 'float k=keyed(c); if(ku.w!=0.){ vec2 d=abs(ku.w)/res; for(int i=0;i<8;i++){ float th=float(i)*.785398; float n=keyed(texture(a,v+vec2(cos(th),sin(th))*d)); k=ku.w<0.?min(k,n):max(k,n); } } vec2 q=cbcr(s), kd=cbcr(kc); float len=length(kd); if(len>.02){ kd/=len; q-=kd*max(0.,dot(q,kd))*ku.z; float y=dot(s,vec3(.299,.587,.114)); s=clamp(vec3(y+1.402*q.y,y-.344136*q.x-.714136*q.y,y+1.772*q.x),0.,1.); } c=vec4(s*c.a*k,c.a*k);',
  },
  mask: {
    head: 'uniform vec4 mu; uniform vec3 mx, my; uniform vec4 m0[8], m1[8], m2[8]; uniform vec2 m3[8]; uniform vec4 corners[64]; vec2 corner(int i){ vec4 p=corners[i/2]; return i%2==0?p.xy:p.zw; }',
    code: `vec3 px=vec3(v.x*res.x,(1.-v.y)*res.y,1.); vec2 at=vec2(dot(mx,px),dot(my,px)); float fine=max(1e-6,length(vec2(mx.x,my.x))), m=0.;
    for(int i=0;i<int(mu.x);i++){ vec4 b0=m0[i], b1=m1[i], b2=m2[i]; vec2 q=at-b0.xy; q=vec2(q.x*b1.x+q.y*b1.y,-q.x*b1.y+q.y*b1.x); float d;
      if(b2.y<.5){ float r=min(b1.z,min(b0.z,b0.w)); vec2 e=abs(q)-b0.zw+r; d=length(max(e,0.))+min(max(e.x,e.y),0.)-r; }
      else if(b2.y<1.5){ vec2 ab=max(b0.zw,1e-3); float k0=length(q/ab), k1=length(q/(ab*ab)); d=k1<1e-9?-min(ab.x,ab.y):k0*(k0-1.)/k1; }
      else { int n=int(m3[i].y), from=int(m3[i].x); if(n<3) d=1e6; else { vec2 z=corner(from); d=dot(q-z,q-z); float sg=1.; for(int j=0,k=n-1;j<n;k=j,j++){ vec2 vj=corner(from+j), vk=corner(from+k), e=vk-vj, w=q-vj, bb=w-e*clamp(dot(w,e)/max(dot(e,e),1e-9),0.,1.); d=min(d,dot(bb,bb)); bvec3 cc=bvec3(q.y>=vj.y,q.y<vk.y,e.x*w.y>e.y*w.x); if(all(cc)||all(not(cc))) sg=-sg; } d=sg*sqrt(d); } }
      float f=max(b2.x,fine), k=1.-smoothstep(-f*.5,f*.5,d-b1.w); if(b2.w>.5) k=1.-k;
      if(i==0) m=b2.z>.5&&b2.z<1.5?1.-k:k; else m=b2.z<.5?max(m,k):b2.z<1.5?min(m,1.-k):min(m,k); }
    c*=m;`,
  },
}
/** px values arrive already scaled to the target size; y is flipped to match canvas coordinates */
const BODY: Record<string, string> = {
  sharpen: `vec2 d=1./res; vec4 c=texture(a,v); o=clamp(c*(1.+4.*u.x)-u.x*(texture(a,v+vec2(d.x,0))+texture(a,v-vec2(d.x,0))+texture(a,v+vec2(0,d.y))+texture(a,v-vec2(0,d.y))),0.,1.); o.a=c.a;`,
  split: `vec2 off=vec2(u.x,-u.y)/res + (v-.5)*u.z/res.x*2.; vec4 r=texture(a,v-off), g=texture(a,v), bb=texture(a,v+off); o=vec4(r.r,g.g,bb.b,max(max(r.a,g.a),bb.a));`,
  key: `vec4 c=texture(a,v); vec3 s=c.a>0.?c.rgb/c.a:c.rgb; float d=s.g-max(s.r,s.b); float k=clamp(1.-d*4.*u.x,0.,1.); s.g=min(s.g, mix(max(s.r,s.b), s.g, k)); o=vec4(s*c.a*k, c.a*k);`,
  dirblur: `vec4 s=vec4(0); for(int i=0;i<24;i++){ float k=float(i)/23.-.5; s+=texture(a,v+vec2(u.x,-u.y)*2.*k/res);} o=s/24.;`,
  radialblur: `vec2 c=vec2(u.y,1.-u.z); vec4 s=vec4(0); for(int i=0;i<24;i++){ float k=1.-u.x*float(i)/23.; s+=texture(a,c+(v-c)*k);} o=s/24.;`,
  dof: `vec2 d=(v-vec2(u.x,1.-u.y))*vec2(res.x/res.y,1.); float amt=smoothstep(u.z*.5, u.z*.5+.35, length(d))*u.w; vec4 s=vec4(0); for(int i=0;i<32;i++){ float r=sqrt((float(i)+.5)/32.), th=float(i)*2.39996; s+=texture(a,v+vec2(cos(th),sin(th))*r*amt/res);} o=s/32.;`,
  distort: `vec2 q=(v-.5)*2.; float r2=dot(q,q); vec2 w=q*(1.+u.x*r2)/(1.+max(u.x,0.)); vec2 t=w*.5+.5; o = (t.x<0.||t.x>1.||t.y<0.||t.y>1.) ? vec4(0) : texture(a,t);`,
  wave: `float s=6.2831/(u.y/100.); vec2 off=vec2(sin(v.y*s+u.z*6.2831)+vn(v*9.+u.z), cos(v.x*s+u.z*6.2831)+vn(v*9.-u.z)-.5)*u.x/res; o=texture(a,v+off);`,
  noise: `vec4 c=texture(a,v); float n=h(floor(v*res)+u.y)-.5; o=vec4(clamp(c.rgb+n*u.x*c.a,0.,1.),c.a);`,
  grain: `vec4 c=texture(a,v); float n=h(floor(v*res/1.5)+u.y)+h(floor(v*res/3.)+u.y*1.7)-1.; float m=1.-abs(luma(c.rgb)*2.-1.)*.6; o=vec4(clamp(c.rgb+n*u.x*.55*m*c.a,0.,1.),c.a);`,
  glitch: `float row=floor(v.y*24.), j=h(vec2(row,u.y)); float dx=j>.72?(h(vec2(row,u.y+7.))-.5)*u.x*.25:0.; vec2 t=vec2(v.x+dx,v.y); float s=u.x*.012*(j>.5?1.:-1.); vec4 g=texture(a,t); o=vec4(texture(a,t+vec2(s,0)).r, g.g, texture(a,t-vec2(s,0)).b, g.a);`,
  damage: `vec4 c=texture(a,v); float k=c.rgb.r; vec3 col=c.rgb; for(int i=0;i<4;i++){ float fi=float(i); float x=h(vec2(fi,u.y)); if(h(vec2(fi+9.,u.y))<u.x) col+=vec3(.5,.48,.42)*smoothstep(1.6/res.x,0.,abs(v.x-x-.004*sin(v.y*20.+fi)))*c.a; } vec2 cell=floor(v*vec2(18.,32.)); if(h(cell+u.y)>1.-u.x*.012){ vec2 f=fract(v*vec2(18.,32.))-.5; col*=smoothstep(.12,.3,length(f)+.12*vn(v*200.)); } col*=1.-u.x*.18*h(vec2(u.y,1.)); o=vec4(clamp(col,0.,c.a),c.a);`,
  rays: `vec2 src=vec2(u.x,1.-u.y); vec4 c=texture(a,v); vec3 s=vec3(0); float decay=1.; for(int i=1;i<=48;i++){ vec2 t=mix(v,src,float(i)/52.); vec3 p=texture(a,t).rgb; s+=max(p-u.w,0.)/(1.-u.w+.001)*decay; decay*=.95; } s*=u.z/12.; o=vec4(c.rgb+s*(1.-c.rgb), max(c.a, clamp(luma(s),0.,1.)));`,
  bloom: `vec4 c=texture(a,v); vec3 s=vec3(0); float w=0.; for(int i=0;i<48;i++){ float r=sqrt((float(i)+.5)/48.), th=float(i)*2.39996; vec3 p=texture(a,v+vec2(cos(th),sin(th))*r*u.z/res).rgb; float g=1.-r*.8; s+=max(p-u.y,0.)/(1.-u.y+.001)*g; w+=g; } s=s/w*u.x*1.8; o=vec4(c.rgb+s*(1.-c.rgb), max(c.a, clamp(luma(s),0.,1.)));`,
  grade: `vec4 c=texture(a,v); vec3 s=c.a>0.?c.rgb/c.a:c.rgb; s=clamp(s*u.z + u.x*(1.-s),0.,1.); s=pow(s, vec3(1./u.y)); o=vec4(s*c.a,c.a);`,
  lut: `vec4 c=texture(a,v); vec3 s=c.a>0.?c.rgb/c.a:c.rgb; vec3 m=texture(lut, s*(u.y-1.)/u.y + .5/u.y).rgb; o=vec4(mix(s,m,u.x)*c.a,c.a);`,
  // the layer lies on a plane that is turned around its middle (k0.xy, in pixels from the top left); every point of the screen looks back along its line to that plane
  tilt: `vec2 mid=k0.z>.5?k0.xy:res*.5; float ca=cos(u.x), sa=sin(u.x), cb=cos(u.y), sb=sin(u.y), D=u.z*res.x; vec2 q=vec2(v.x*res.x,(1.-v.y)*res.y)-mid;
    vec3 ex=vec3(cb,sa*sb,-ca*sb), ey=vec3(0.,ca,sa), n=vec3(sb,-sa*cb,ca*cb); float den=n.z*D-dot(n.xy,q), t=n.z*D/max(den,1e-3); vec3 P=vec3(q*t,D*(1.-t)); vec2 w=(vec2(dot(P,ex),dot(P,ey))+mid)/res; w.y=1.-w.y; vec2 dx=dFdx(w), dy=dFdy(w);
    if(den<=0.) o=vec4(0.); else { vec4 s=vec4(0.); for(int i=0;i<4;i++) s+=texture(a,w+dx*(float(i%2)*.5-.25)+dy*(float(i/2)*.5-.25)); vec2 e=clamp(min(w,1.-w)/max(abs(dx)+abs(dy),1e-6)+.5,0.,1.); o=s*.25*e.x*e.y; }`,
  // what is within reach of the edge of the visible part; beyond the frame there is nothing
  outline: `vec4 c=texture(a,v); float m=k1.y>.5?1.:0., rings=clamp(ceil(k1.x/5.),2.,12.); for(int r=1;r<=12;r++){ if(float(r)>rings) break; for(int i=0;i<24;i++){ float th=(float(i)+float(r)*.38)*.2617994; vec2 z=v+vec2(cos(th),sin(th))*k1.x*float(r)/rings/res; float s=(z.x<0.||z.x>1.||z.y<0.||z.y>1.)?0.:texture(a,z).a; m=k1.y>.5?min(m,s):max(m,s); } }
    o=k1.y>.5?vec4(mix(k0.rgb*c.a,c.rgb,min(1.,m/max(c.a,1e-3))),c.a):c+vec4(k0.rgb,1.)*max(0.,m-c.a);`,
  // transitions: a = outgoing, b = incoming, u.x = progress, u.y = direction
  camera3d: `float t=u.x; float ang=t*3.14159; bool back=t>.5; float th=back?(3.14159-ang):ang; vec2 q=v-.5; q.x*=u.y; float z=1.+q.x*sin(th)/max(.2,cos(th))*.9; float x=q.x/max(.02,cos(th))/max(.2,z); float y=q.y/max(.2,z); x*=u.y; vec2 t2=vec2(x,y)*(1.+.25*sin(ang))+.5; if(t2.x<0.||t2.x>1.||t2.y<0.||t2.y>1.) o=vec4(0,0,0,1); else { o=back?texture(b,t2):texture(a,t2); o.rgb*=1.-.55*sin(th); }`,
  liquid: `float t=u.x, k=sin(t*3.14159); vec2 n=vec2(vn(v*5.+t*3.), vn(v*5.+19.-t*3.))-.5; float m=smoothstep(-.12,.12, t*1.5-.25 - (vn(v*3.+4.)*.6+ (u.y>0.?1.-v.x:v.x)*.4)); o=mix(texture(a,v+n*k*.16), texture(b,v-n*k*.16), m);`,
  particles: `float t=u.x; vec2 cell=floor(v*res/(res.x/60.)); float d=h(cell); float k=clamp((t*1.7-d*.7),0.,1.); vec2 drift=vec2((h(cell+3.)-.5)*.25+u.y*.2, h(cell+5.)*.3)*k; vec4 from=texture(a, v-drift); vec2 f=fract(v*res/(res.x/60.))-.5; float shown=k<.001?1.:smoothstep(.72*(1.-k), .72*(1.-k)-.12, length(f)); vec4 top=from*shown*(1.-k*k); o=top+texture(b,v)*(1.-top.a);`,
}

interface Gl { canvas: HTMLCanvasElement; gl: WebGL2RenderingContext; programs: Map<string, WebGLProgram>; tex: WebGLTexture[]; luts: Map<string, WebGLTexture>; curves: Map<string, WebGLTexture>; between: { tex: WebGLTexture; frame: WebGLFramebuffer; w: number; h: number }[] }
let shared: Gl | null | undefined
function context(): Gl | null {
  if (shared !== undefined) return shared
  const canvas = document.createElement('canvas'), gl = canvas.getContext('webgl2', { premultipliedAlpha: true, antialias: false })
  if (!gl) return (shared = null)
  canvas.addEventListener('webglcontextlost', () => { shared = undefined })
  const buf = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, buf); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW)
  return (shared = { canvas, gl, programs: new Map(), tex: [gl.createTexture()!, gl.createTexture()!], luts: new Map(), curves: new Map(), between: [] })
}
export const gpuAvailable = () => !!context()
const source = (name: string) => {
  if (BODY[name]) return `${HEAD}void main(){ ${BODY[name]} }`
  const parts = name.split('+').map((n) => POINT[n]!)
  return `${HEAD}${parts.map((x) => x.head).join('\n')}
void main(){ vec4 c=texture(a,v); ${parts.map((x) => `{ vec3 s=c.a>0.?c.rgb/c.a:c.rgb; ${x.code} }`).join('\n')} o=c; }`
}
function program(c: Gl, name: string) {
  let p = c.programs.get(name)
  if (p) return p
  const gl = c.gl, make = (type: number, src: string) => { const s = gl.createShader(type)!; gl.shaderSource(s, src); gl.compileShader(s); if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(`${name}: ${gl.getShaderInfoLog(s)}`); return s }
  p = gl.createProgram()!
  gl.attachShader(p, make(gl.VERTEX_SHADER, VERT)); gl.attachShader(p, make(gl.FRAGMENT_SHADER, source(name))); gl.bindAttribLocation(p, 0, 'p'); gl.linkProgram(p)
  c.programs.set(name, p)
  return p
}
/** Values of one pass: `u`, a 3D table, a line of colours on `b`, and what its own code asks for by name. */
interface Step { name: string; u: number[]; /** looks at its neighbours too, so it can only be the first of a group */ around?: boolean; lut?: WebGLTexture; line?: WebGLTexture; more?: Record<string, { size: 2 | 3 | 4; data: number[] }> }
/** Draws one pass. Its picture comes from the page, or from the pass before it, which is still on the card. */
function draw(c: Gl, step: Step, inputs: TexImageSource[] | WebGLTexture, w: number, h: number) {
  const gl = c.gl, p = program(c, step.name), u = step.u
  gl.viewport(0, 0, w, h); gl.useProgram(p)
  gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, true); gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, true)
  if (Array.isArray(inputs)) inputs.forEach((src, i) => {
    gl.activeTexture(gl.TEXTURE0 + i); gl.bindTexture(gl.TEXTURE_2D, c.tex[i]!)
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, src)
    smooth(gl)
  })
  else { gl.activeTexture(gl.TEXTURE0); gl.bindTexture(gl.TEXTURE_2D, inputs) }
  const loc = (n: string) => gl.getUniformLocation(p, n)
  gl.uniform1i(loc('a'), 0); gl.uniform1i(loc('b'), 1); gl.uniform1i(loc('lut'), 2)
  gl.uniform2f(loc('res'), w, h); gl.uniform4f(loc('u'), u[0] ?? 0, u[1] ?? 0, u[2] ?? 0, u[3] ?? 0)
  for (const [n, v] of Object.entries(step.more ?? {})) if (v.data.length) gl[`uniform${v.size}fv`](loc(n), v.data)
  if (step.line) { gl.activeTexture(gl.TEXTURE1); gl.bindTexture(gl.TEXTURE_2D, step.line) }
  if (step.lut) { gl.activeTexture(gl.TEXTURE2); gl.bindTexture(gl.TEXTURE_3D, step.lut) }
  gl.enableVertexAttribArray(0); gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0)
  gl.clearColor(0, 0, 0, 0); gl.clear(gl.COLOR_BUFFER_BIT); gl.drawArrays(gl.TRIANGLES, 0, 3)
}
function smooth(gl: WebGL2RenderingContext) { for (const [k, v] of [[gl.TEXTURE_MIN_FILTER, gl.LINEAR], [gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE], [gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE]] as const) gl.texParameteri(gl.TEXTURE_2D, k, v) }
/** A picture between two passes, of the size being drawn. */
function between(c: Gl, i: number, w: number, h: number) {
  const gl = c.gl
  let b = c.between[i]
  if (!b) c.between[i] = b = { tex: gl.createTexture()!, frame: gl.createFramebuffer()!, w: 0, h: 0 }
  gl.bindFramebuffer(gl.FRAMEBUFFER, b.frame)
  if (b.w !== w || b.h !== h) {
    gl.activeTexture(gl.TEXTURE0); gl.bindTexture(gl.TEXTURE_2D, b.tex)
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, w, h, 0, gl.RGBA, gl.UNSIGNED_BYTE, null); smooth(gl)
    gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, b.tex, 0); b.w = w; b.h = h
  }
  return b
}
/** Passes one after the other: the picture goes to the card once and comes back once. */
function run(c: Gl, steps: Step[], inputs: TexImageSource[], w: number, h: number) {
  const gl = c.gl
  if (c.canvas.width !== w || c.canvas.height !== h) { c.canvas.width = w; c.canvas.height = h }
  let from: TexImageSource[] | WebGLTexture = inputs
  steps.forEach((step, i) => {
    const last = i === steps.length - 1, to = last ? null : between(c, i % 2, w, h)
    if (last) gl.bindFramebuffer(gl.FRAMEBUFFER, null)
    draw(c, step, from, w, h)
    if (to) from = to.tex
  })
  return c.canvas
}
function curveTexture(c: Gl, key: string, data: Uint8Array) {
  let t = c.curves.get(key)
  if (t) return t
  const gl = c.gl
  t = gl.createTexture()!
  gl.activeTexture(gl.TEXTURE1); gl.bindTexture(gl.TEXTURE_2D, t)
  gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false); gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false)
  gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, 256, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, data); smooth(gl)
  c.curves.set(key, t)
  if (c.curves.size > 40) { const old = c.curves.keys().next().value!; gl.deleteTexture(c.curves.get(old)!); c.curves.delete(old) }
  return t
}
function lutTexture(c: Gl, l: Lut) {
  const key = `${l.id}:${l.data.length}:${l.data.slice(0, 24)}:${l.data.slice(-24)}`
  let t = c.luts.get(key)
  if (t) return t
  const gl = c.gl, bytes = Uint8Array.from(atob(l.data), (x) => x.charCodeAt(0))
  t = gl.createTexture()!
  gl.activeTexture(gl.TEXTURE2); gl.bindTexture(gl.TEXTURE_3D, t)
  gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false); gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false); gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1)
  gl.texImage3D(gl.TEXTURE_3D, 0, gl.RGB8, l.size, l.size, l.size, 0, gl.RGB, gl.UNSIGNED_BYTE, bytes)
  for (const [k, v] of [[gl.TEXTURE_MIN_FILTER, gl.LINEAR], [gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE], [gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE], [gl.TEXTURE_WRAP_R, gl.CLAMP_TO_EDGE]] as const) gl.texParameteri(gl.TEXTURE_3D, k, v)
  c.luts.set(key, t)
  return t
}
/** Where the layer lies: from pixels of the picture to its own box, and the size of that box. */
export interface Box { inverse: DOMMatrix; w: number; h: number }
function maskStep(shapes: MaskShape[], box: Box): Step {
  const { inverse: m, w, h } = box, m0: number[] = [], m1: number[] = [], m2: number[] = [], m3: number[] = [], corners: number[] = []
  for (const s of shapes) {
    m0.push((s.x - 0.5) * w, (s.y - 0.5) * h, (s.w * w) / 2, (s.h * h) / 2)
    m1.push(Math.cos(s.rotate), Math.sin(s.rotate), s.round * w, s.grow * w)
    m2.push(s.feather * w, ['rectangle', 'ellipse', 'polygon'].indexOf(s.kind), ['add', 'subtract', 'intersect'].indexOf(s.mode), s.invert ? 1 : 0)
    m3.push(corners.length / 2, s.kind === 'polygon' ? s.points.length : 0)
    if (s.kind === 'polygon') for (const [x, y] of s.points) corners.push((x / 100 - 0.5) * s.w * w, (y / 100 - 0.5) * s.h * h)
  }
  if (corners.length % 4) corners.push(0, 0)
  return { name: 'mask', u: [], more: { mu: { size: 4, data: [shapes.length, 0, 0, 0] }, mx: { size: 3, data: [m.a, m.c, m.e] }, my: { size: 3, data: [m.b, m.d, m.f] }, m0: { size: 4, data: m0 }, m1: { size: 4, data: m1 }, m2: { size: 4, data: m2 }, m3: { size: 2, data: m3 }, corners: { size: 4, data: corners } } }
}
/** What the card has to do for a pass, or null when there is nothing to do. */
function stepOf(c: Gl, pass: Pass, unit: number, luts: Lut[] | undefined, box?: Box): Step | null {
  switch (pass.type) {
    case 'sharpen': return { name: pass.type, u: [pass.amount] }
    case 'split': return { name: pass.type, u: [pass.dx * unit, pass.dy * unit, pass.radial * unit] }
    case 'key': return { name: pass.type, u: [pass.strength] }
    case 'dirblur': return { name: pass.type, u: [pass.x * unit, pass.y * unit] }
    case 'radialblur': return { name: pass.type, u: [pass.amount, pass.x, pass.y] }
    case 'dof': return { name: pass.type, u: [pass.x, pass.y, pass.range, pass.blur * unit] }
    case 'distort': return { name: pass.type, u: [pass.k] }
    case 'wave': return { name: pass.type, u: [pass.amount * unit, pass.scale, pass.phase] }
    case 'noise': case 'grain': return { name: pass.type, u: [pass.amount, pass.seed] }
    case 'glitch': case 'damage': return { name: pass.type, u: [pass.amount, pass.seed] }
    case 'rays': return { name: pass.type, u: [pass.x, pass.y, pass.strength, pass.threshold] }
    case 'bloom': return { name: pass.type, u: [pass.strength, pass.threshold, pass.radius * unit] }
    case 'grade': return { name: pass.type, u: [pass.lift, pass.gamma, pass.gain] }
    case 'lut': { const l = luts?.find((x) => x.id === pass.id); return l ? { name: 'lut', u: [pass.mix, l.size], lut: lutTexture(c, l) } : null }
    case 'wheels': return { name: 'wheels', u: [], more: { wu: { size: 4, data: [pass.saturation, 0, 0, 0] }, wl: { size: 3, data: pass.lift }, wg: { size: 3, data: pass.gamma }, wh: { size: 3, data: pass.gain } } }
    case 'curves': return { name: 'curves', u: [], more: { cu: { size: 4, data: [pass.mix, 0, 0, 0] } }, line: curveTexture(c, pass.table.key, pass.table.data) }
    case 'hues': return { name: 'hues', u: [], more: { hb: { size: 3, data: pass.bands.flat() } } }
    case 'tilt': { // the further away the eye, the flatter
      const m = box?.inverse.inverse(), mid = m && Number.isFinite(m.e) && Number.isFinite(m.f) ? [m.e, m.f, 1, 0] : [0, 0, 0, 0]
      return { name: 'tilt', u: [pass.x, pass.y, 0.7 / Math.max(0.05, pass.depth)], more: { k0: { size: 4, data: mid } } }
    }
    case 'outline': return { name: 'outline', u: [], more: { k0: { size: 4, data: [...pass.color, 1] }, k1: { size: 4, data: [pass.width * unit, pass.inside ? 1 : 0, 0, 0] } } }
    case 'chroma': return { name: 'chroma', u: [], around: pass.edge !== 0, more: { ku: { size: 4, data: [pass.tolerance, pass.softness, pass.spill, pass.edge * unit] }, kc: { size: 3, data: pass.key } } }
    case 'mask': { // a layer without any size has no place for a mask, and nothing to cut
      const m = box?.inverse
      return m && [m.a, m.b, m.c, m.d, m.e, m.f].every(Number.isFinite) ? maskStep(pass.shapes, box) : null
    }
  }
}
/** Point passes in a row become one step, unless the same one comes twice. */
function together(steps: Step[]): Step[] {
  const out: Step[] = []
  for (const s of steps) {
    const last = out.at(-1)
    if (last && POINT[s.name] && !s.around && last.name.split('+').every((n) => POINT[n] && n !== s.name)) out[out.length - 1] = { ...last, name: `${last.name}+${s.name}`, line: last.line ?? s.line, more: { ...last.more, ...s.more } }
    else out.push(s)
  }
  return out
}
/** Apply passes to `target` in place, in their order. `unit` converts 400-px-frame values to target pixels. */
export function applyPasses(target: CanvasRenderingContext2D, passes: Pass[], unit: number, luts: Lut[] | undefined, box?: Box): boolean {
  if (!passes.length) return false
  const c = context()
  if (!c) return false
  const steps = together(passes.map((p) => stepOf(c, p, unit, luts, box)).filter((s) => s !== null))
  if (!steps.length) return false
  const out = run(c, steps, [target.canvas], target.canvas.width, target.canvas.height)
  target.save(); target.setTransform(1, 0, 0, 1, 0, 0); target.globalCompositeOperation = 'copy'; target.filter = 'none'; target.globalAlpha = 1; target.drawImage(out, 0, 0); target.restore()
  return true
}
export const applyPass = (target: CanvasRenderingContext2D, pass: Pass, unit: number, luts: Lut[] | undefined) => applyPasses(target, [pass], unit, luts)
export function mixFrames(kind: 'camera3d' | 'liquid' | 'particles', from: HTMLCanvasElement, to: HTMLCanvasElement, progress: number, dir: number): HTMLCanvasElement | null {
  const c = context()
  return c ? run(c, [{ name: kind, u: [progress, dir] }], [from, to], from.width, from.height) : null
}
